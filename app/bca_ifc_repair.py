"""BCA Test Model IFC Check & Repair - engine (runs in desktop Python and in the browser via Pyodide).

Per file:
  1. read bytes, IFC4 gate
  2. full IFC4 check (schema + where-rules) on a check copy (empty typed values blanked)
  3. plan repairs B -> C -> D -> A on the in-memory model (nothing written yet)
  4. apply the plan as record-level text edits (untouched records stay byte-identical)
  5. full IFC4 check again; roll back if any new error appears
  5b. before/after integrity check: roll back if anything changed that the repairs did not mean to change
  6. build report rows (to fix manually + repair log)
"""
import re, os, json, time, tempfile, collections, uuid, copy, gc
import ifcopenshell
import ifcopenshell.validate as _validate

ENGINE_VERSION = "0.3.0"

# ------------------------------------------------------------------ check

_EMPTY_TYPED = re.compile(rb"(?<![=A-Z0-9_])IFC[A-Z0-9_]+\(\s*\)")


def _blank_empty_values(data: bytes) -> bytes:
    return _EMPTY_TYPED.sub(b"$", data)


def full_check(data: bytes, tmpdir: str):
    """Return (statements, crashed_message). Never leaves ifcopenshell settings changed."""
    path = os.path.join(tmpdir, "check.ifc")
    with open(path, "wb") as fh:
        fh.write(_blank_empty_values(data))
    h = _validate.json_logger()
    saved = ifcopenshell.settings.unpack_non_aggregate_inverses
    crash = None
    try:
        _validate.validate(path, h, express_rules=True)
    except Exception as e:  # keep what was logged so far
        crash = str(e)[:300]
    finally:
        ifcopenshell.settings.unpack_non_aggregate_inverses = saved
    out = []
    for s in h.statements:
        inst = s.get("instance")
        iid = None
        if inst is not None:
            try:
                iid = inst.id()
            except Exception:
                m = re.match(r"#(\d+)=", str(inst))
                iid = int(m.group(1)) if m else None
        msg = str(s.get("message") or "")
        out.append({
            "id": iid,
            "inst": str(inst)[:300] if inst is not None else "",
            "rule": str(s.get("attribute") or ""),
            "msg": msg.split("\n")[0][:300],
            "full": msg[:2000],
        })
    return out, crash


def _sig(e):
    return (e["id"], e["rule"], e["msg"])


# ------------------------------------------------------------------ STEP text records

class StepText:
    """Index of the DATA records of a STEP file, by id, as byte spans (record + its line ending)."""

    def __init__(self, data: bytes):
        self.data = data
        self.spans = {}
        i = data.find(b"DATA;")
        end = data.rfind(b"ENDSEC;")
        n = len(data)
        rec = re.compile(rb"#(\d+)\s*=")
        while i < end:
            m = rec.search(data, i, end)
            if not m:
                break
            start = m.start()
            j = m.end()
            inq = False
            while j < n:
                c = data[j]
                if inq:
                    if c == 39:  # '
                        if j + 1 < n and data[j + 1] == 39:
                            j += 2
                            continue
                        inq = False
                elif c == 39:
                    inq = True
                elif c == 59:  # ;
                    break
                j += 1
            k = j + 1
            if data[k:k + 2] == b"\r\n":
                k += 2
            elif data[k:k + 1] in (b"\n", b"\r"):
                k += 1
            self.spans[int(m.group(1))] = (start, j + 1, k)
            i = k

    def record(self, iid):
        s, e, _ = self.spans[iid]
        return self.data[s:e]

    @staticmethod
    def split_record(rec: bytes):
        """'#1=IFCX(a,b,(c,d));' -> (prefix '#1=IFCX', [args]) at top level."""
        p = rec.index(b"(")
        prefix = rec[:p]
        body = rec[p + 1: rec.rindex(b")")]
        args, depth, inq, cur, j = [], 0, False, bytearray(), 0
        while j < len(body):
            c = body[j]
            if inq:
                cur.append(c)
                if c == 39:
                    if j + 1 < len(body) and body[j + 1] == 39:
                        cur.append(39)
                        j += 1
                    else:
                        inq = False
            elif c == 39:
                inq = True
                cur.append(c)
            elif c == 40:
                depth += 1
                cur.append(c)
            elif c == 41:
                depth -= 1
                cur.append(c)
            elif c == 44 and depth == 0:
                args.append(bytes(cur))
                cur = bytearray()
            else:
                cur.append(c)
            j += 1
        args.append(bytes(cur))
        return prefix, args

    @staticmethod
    def join_record(prefix: bytes, args):
        return prefix + b"(" + b",".join(args) + b");"


def _remove_refs_from_list(arg: bytes, ids):
    inner = arg.strip()
    assert inner.startswith(b"(") and inner.endswith(b")")
    items = [x for x in inner[1:-1].split(b",") if x]
    keep = [x for x in items if not (x.strip().startswith(b"#") and int(x.strip()[1:]) in ids)]
    return b"(" + b",".join(keep) + b")", len(keep)


def new_guid():
    return ifcopenshell.guid.compress(uuid.uuid4().hex)


# ------------------------------------------------------------------ planning

CONTAINER_CLASSES = ("IfcStair", "IfcRamp", "IfcRoof", "IfcCurtainWall", "IfcElementAssembly")
KEEP_IF_ORPHAN = ("IfcProject", "IfcOwnerHistory", "IfcRepresentationContext", "IfcUnitAssignment",
                  "IfcNamedUnit", "IfcApplication", "IfcPersonAndOrganization", "IfcOrganization", "IfcPerson")


class Plan:
    def __init__(self, model, text):
        self.m = model
        self.t = text
        self.delete = set()           # ids
        self.retype = {}              # id -> new keyword (bytes) and arg fixes
        self.new_records = []         # bytes records to append
        self.log = []                 # (code, element description, detail)
        self.problems = []
        self.next_id = max(text.spans) + 1 if text.spans else 1
        self._detach = {}

    # ---- helpers
    def desc(self, e):
        name = getattr(e, "Name", None)
        tag = getattr(e, "Tag", None)
        s = f"{e.is_a()} #{e.id()}"
        if name:
            s += f" '{name}'"
        if tag:
            s += f" (ID {tag})"
        return s

    def live_refs(self, e):
        return [r for r in self.m.get_inverse(e) if r.id() not in self.delete]

    def delete_with_cleanup(self, roots):
        """Mark roots for deletion, cascade to relationships that become empty and to orphaned
        dependent data (placements, property sets, representations, geometry ...)."""
        todo = list(roots)
        while todo:
            e = todo.pop()
            if e.id() in self.delete:
                continue
            self.delete.add(e.id())
            # referrers that cannot live without e
            for r in self.m.get_inverse(e):
                if r.id() in self.delete:
                    continue
                if self._referrer_dies(r, e):
                    todo.append(r)
            # things e referred to that may now be orphaned
            for sub in self._forward_refs(e):
                if sub.id() in self.delete:
                    continue
                if any(sub.is_a(k) for k in KEEP_IF_ORPHAN):
                    continue
                if sub.is_a("IfcProduct") or sub.is_a("IfcGroup") or sub.is_a("IfcContext"):
                    continue
                if sub.is_a("IfcMaterialDefinition"):
                    continue  # shared material library stays
                if not self.live_refs(sub):
                    todo.append(sub)

    def _forward_refs(self, e):
        out = []

        def walk(v):
            if isinstance(v, ifcopenshell.entity_instance):
                if v.id():
                    out.append(v)
                else:
                    for x in v:
                        walk(x)
            elif isinstance(v, (list, tuple)):
                for x in v:
                    walk(x)
        for v in e:
            walk(v)
        return out

    def _referrer_dies(self, r, e):
        """Does referrer r have to be deleted when e is deleted?"""
        decl = r.wrapped_data.declaration().as_entity()
        for i, attr in enumerate(decl.all_attributes()):
            v = r[i]
            hit_single = isinstance(v, ifcopenshell.entity_instance) and v.id() == e.id()
            hit_list = isinstance(v, (list, tuple)) and any(
                isinstance(x, ifcopenshell.entity_instance) and x.id() == e.id() for x in v)
            if hit_single:
                if r.is_a("IfcRelationship") or r.is_a("IfcStyledItem") or r.is_a("IfcPresentationLayerAssignment"):
                    return True
                if attr.optional():
                    return False   # will be set to $
                return True
            if hit_list:
                remaining = [x for x in v if not (isinstance(x, ifcopenshell.entity_instance)
                                                  and (x.id() == e.id() or x.id() in self.delete))]
                if not remaining:
                    if attr.optional():
                        return False
                    return True
        return False

    # ---- B: empty container elements
    def plan_B(self):
        hits = []
        for cls in CONTAINER_CLASSES:
            for e in self.m.by_type(cls):
                if e.Representation is not None:
                    continue
                parts = self._all_parts(e)
                if any(p.Representation is not None for p in parts):
                    continue
                hits.append((e, parts))
        for e, parts in hits:
            typ = None
            for rel in getattr(e, "IsTypedBy", []) or []:
                typ = rel.RelatingType
            self.delete_with_cleanup([e] + parts)
            detail = "removed element with no shape" + (f" and its {len(parts)} empty parts" if parts else "")
            if typ is not None and typ.id() in self.delete:
                detail += f"; its type {typ.is_a()} '{typ.Name}' was used by nothing else and was removed"
            self.log.append(("B", self.desc(e), detail))
        return len(hits)

    def _all_parts(self, e, seen=None):
        """All parts below e, through aggregation (IsDecomposedBy) and nesting (IsNestedBy).
        Each element is visited once, so a loop of relationships cannot run forever."""
        seen = set() if seen is None else seen
        seen.add(e.id())
        out = []
        for inv in ("IsDecomposedBy", "IsNestedBy"):
            for rel in getattr(e, inv, []) or []:
                for p in rel.RelatedObjects:
                    if p.id() in seen:
                        continue
                    seen.add(p.id())
                    out.append(p)
                    out.extend(self._all_parts(p, seen))
        return out

    # ---- C: virtual space boundary with no element
    def plan_C(self):
        n = 0
        for b in self.m.by_type("IfcRelSpaceBoundary"):
            if b.id() in self.delete:
                continue
            if b.RelatedBuildingElement is None:
                self.delete_with_cleanup([b])
                sp = b.RelatingSpace
                self.log.append(("C", self.desc(b), f"removed space boundary with no element "
                                 f"({b.PhysicalOrVirtualBoundary}) of space "
                                 f"{sp.is_a()} '{getattr(sp, 'Name', '')}'"))
                n += 1
        return n

    # ---- D: element linked to a type of a different kind -> type follows the element
    def plan_D(self, before, bad_ids):
        S = ifcopenshell.ifcopenshell_wrapper.schema_by_name("IFC4")
        want = {}  # element id -> expected type class
        for e in before:
            if not e["id"] or not ("CorrectTypeAssigned" in e["rule"] or "CorrectStyleAssigned" in e["rule"]):
                continue
            m = re.search(r"'ifc4\.(ifc[a-z0-9]+)' in typeof", e["full"].lower())
            if not m:
                continue
            try:
                decl = S.declaration_by_name(m.group(1))
                want[e["id"]] = decl.name()
            except Exception:
                continue
        by_type = collections.defaultdict(list)
        for oid, tcls in want.items():
            if oid in self.delete or oid in bad_ids:
                continue
            o = self.m.by_id(oid)
            rels = [r for r in (o.IsTypedBy or [])]
            if len(rels) != 1:
                continue
            t = rels[0].RelatingType
            if t.id() in bad_ids or t.id() in self.delete:
                continue
            by_type[t.id()].append((o, tcls))
        n = 0
        for tid, items in by_type.items():
            t = self.m.by_id(tid)
            users = []
            for rel in t.Types or []:
                users.extend(x for x in rel.RelatedObjects if x.id() not in self.delete)
            wrong_ids = {o.id() for o, _ in items}
            kinds = collections.defaultdict(list)
            for o, tcls in items:
                kinds[tcls].append(o)
            others = [u for u in users if u.id() not in wrong_ids]
            if not others and len(kinds) == 1:
                tcls = next(iter(kinds))
                rec = self._converted(t, tcls)
                if rec is None:
                    continue
                self.retype[t.id()] = b"#%d=" % t.id() + rec + b";"
                for o in kinds[tcls]:
                    self.log.append(("D", self.desc(o), f"type '{t.Name}' changed from {t.is_a()} to {tcls}"))
                    n += 1
            else:
                for tcls, objs in kinds.items():
                    rec = self._converted(t, tcls, copy=True)
                    if rec is None:
                        continue
                    nid = self._add_record(rec)
                    rid = self._add_record(b"IFCRELDEFINESBYTYPE('%s',%s,$,$,(%s),#%d)" % (
                        new_guid().encode(), StepText.split_record(self.t.record(t.id()))[1][1],
                        b",".join(b"#%d" % o.id() for o in objs), nid))
                    self._detach.setdefault("types", set()).update(o.id() for o in objs)
                    for o in objs:
                        self.log.append(("D", self.desc(o), f"linked to new {tcls} #{nid} copied from {t.is_a()} '{t.Name}'"))
                        n += 1
        return n

    def snapshot(self):
        return (set(self.delete), dict(self.retype), len(self.new_records), len(self.log),
                self.next_id, copy.deepcopy(self._detach))

    def restore(self, snap):
        self.delete, self.retype, n_new, n_log, self.next_id, self._detach = snap
        del self.new_records[n_new:]
        del self.log[n_log:]

    def _add_record(self, body):
        nid = self.next_id
        self.next_id += 1
        self.new_records.append(b"#%d=%s;" % (nid, body))
        return nid

    def _converted(self, t, tcls, copy=False):
        """Record body (KEYWORD(args)) for type t rewritten as class tcls. Keeps the 9 common
        IfcElementType attributes (GlobalId .. ElementType); PredefinedType kept if valid."""
        S = ifcopenshell.ifcopenshell_wrapper.schema_by_name("IFC4")
        try:
            td = S.declaration_by_name(tcls).as_entity()
        except Exception:
            td = None
        base_ok = False
        d = td
        while d is not None:
            if d.name() in ("IfcElementType", "IfcSpatialElementType"):
                base_ok = True
                break
            d = d.supertype()
        src = self.t.record(t.id())
        prefix, args = StepText.split_record(src)
        if not base_ok or len(args) < 9:
            self.problems.append(("D-skip", self.desc(t), f"cannot convert to {tcls}"))
            return None
        attrs = td.all_attributes()
        new = list(args[:9])
        if copy:
            new[0] = b"'" + new_guid().encode() + b"'"
            # HasPropertySets (new[5]) is kept: IFC4 allows a property set to belong to more than
            # one type, so the elements keep the type properties they had before.
        old_pdt = args[-1].strip() if len(args) > 9 else b"$"
        for a in attrs[9:]:
            ty = a.type_of_attribute()
            while hasattr(ty, "declared_type") and not hasattr(ty, "enumeration_items"):
                ty = ty.declared_type()
            if hasattr(ty, "enumeration_items"):
                items = set(ty.enumeration_items())
                val = old_pdt.strip(b".").decode(errors="replace") if a.name() == "PredefinedType" else ""
                if val in items and not (val == "USERDEFINED" and new[8].strip() == b"$"):
                    new.append(b"." + val.encode() + b".")
                elif "NOTDEFINED" in items:
                    new.append(b".NOTDEFINED.")
                elif a.optional():
                    new.append(b"$")
                else:
                    self.problems.append(("D-skip", self.desc(t), f"no value for {tcls}.{a.name()}"))
                    return None
            elif a.optional():
                new.append(b"$")
            else:
                self.problems.append(("D-skip", self.desc(t), f"no value for {tcls}.{a.name()}"))
                return None
        return tcls.upper().encode() + b"(" + b",".join(new) + b")"

    # ---- A: unused shape representations
    def plan_A(self):
        n = 0
        for r in self.m.by_type("IfcShapeRepresentation"):
            if r.id() in self.delete:
                continue
            used = [x for x in self.live_refs(r) if x.is_a("IfcProductRepresentation")
                    or x.is_a("IfcRepresentationMap") or x.is_a("IfcShapeAspect")]
            if not used:
                self.delete_with_cleanup([r])
                n += 1
        if n:
            self.log.append(("A", f"{n} IfcShapeRepresentation", "removed shape data not used by any element, type or shape aspect"))
        return n

    # ---- build text
    def build(self):
        data = self.t.data
        edits = {}  # id -> replacement bytes (b"" = delete line)
        for iid in self.delete:
            if iid in self.t.spans:
                edits[iid] = None
        for iid, rec in self.retype.items():
            if iid not in self.delete:
                edits[iid] = rec
        detach = self._detach.get("types", set())
        # referrers of deleted entities that survive: drop references
        touched = set()
        for iid in self.delete:
            e = self.m.by_id(iid)
            for r in self.m.get_inverse(e):
                if r.id() not in self.delete:
                    touched.add(r.id())
        if detach:
            for o in detach:
                for rel in self.m.by_id(o).IsTypedBy or []:
                    touched.add(rel.id())
        for rid in touched:
            rec = edits.get(rid) or self.t.record(rid)
            prefix, args = StepText.split_record(rec)
            r = self.m.by_id(rid)
            decl = r.wrapped_data.declaration().as_entity()
            gone = set(self.delete)
            if r.is_a("IfcRelDefinesByType"):
                gone |= detach
            for i, attr in enumerate(decl.all_attributes()):
                a = args[i].strip()
                if a.startswith(b"#") and int(a[1:]) in gone:
                    if not attr.optional():
                        raise RuntimeError(f"cannot drop required reference in #{rid}")
                    args[i] = b"$"
                elif a.startswith(b"(") and b"#" in a:
                    new, left = _remove_refs_from_list(a, gone)
                    if new != a:
                        if left == 0:
                            if attr.optional():
                                new = b"$"
                            elif r.is_a("IfcRelationship"):
                                args = None
                                break
                            else:
                                raise RuntimeError(f"list became empty in #{rid}")
                        args[i] = new
            if args is None:
                edits[rid] = None
                continue
            edits[rid] = StepText.join_record(prefix, args)
        # assemble
        out = bytearray()
        pos = 0
        for iid, (s, e, k) in sorted(self.t.spans.items(), key=lambda kv: kv[1][0]):
            if iid not in edits:
                continue
            out += data[pos:s]
            if edits[iid] is None:
                pos = k
            else:
                out += edits[iid]
                pos = e
        tail_at = data.rfind(b"ENDSEC;")
        out += data[pos:tail_at]
        if self.new_records:
            nl = b"\r\n" if b"\r\n" in data[:2000] else b"\n"
            out += nl.join(self.new_records) + nl
        out += data[tail_at:]
        return bytes(out)


# ------------------------------------------------------------------ report classification

PARSE_HINTS = ("Expected ", "Index ", "enumeration literal", "Invalid attribute value", "Attribute not optional")


def classify(errs, model, data):
    """Turn remaining errors into 'to fix manually' rows: list of (element, error, what_to_fix)."""
    rows = []
    seen = set()
    AGAIN = "export the model again as IFC4 without changing the IFC file afterwards, and run the tool again."

    def ent(iid):
        try:
            e = model.by_id(iid)
            name = getattr(e, "Name", None)
            tag = getattr(e, "Tag", None)
            s = e.is_a()
            if name:
                s += f" '{name}'"
            if tag:
                s += f" (ID {tag})"
            return s
        except Exception:
            return f"#{iid}"

    def cls_of(iid, inst):
        try:
            return model.by_id(iid).is_a()
        except Exception:
            m = re.match(r"#\d+=(\w+)\(", inst or "")
            return m.group(1) if m else "element"

    # elements whose line itself is malformed: one row each
    malformed = {}
    for e in errs:
        msg = e["msg"]
        if not e["id"]:
            continue
        m = re.match(r"Expected (\d+) attribute values, found (\d+)", msg)
        if m:
            malformed[e["id"]] = ("count", m.group(1), m.group(2))
            continue
        m = re.search(r"enumeration literal '([^']+)' is not (?:valid|expected)", msg)
        if m and e["id"] not in malformed:
            malformed[e["id"]] = ("enum", m.group(1), None)
    for iid, (kind, x, y) in malformed.items():
        c = cls_of(iid, "")
        if kind == "count":
            rows.append((ent(iid), f"IFC schema error: this element is not written in the IFC4 format. IFC4 needs {x} values for an {c}, but this line has {y}.",
                         "Please check this element and its export settings (Export to IFC As, IFC Predefined Type), " + AGAIN))
        else:
            rows.append((ent(iid), f"IFC schema error: this element has the predefined type \"{x}\", which is not allowed for an {c}.",
                         "Please check the IFC predefined type set for this element and its type, " + AGAIN))
    bad = set(malformed)

    def type_of(iid):
        try:
            return {r.RelatingType.id() for r in (model.by_id(iid).IsTypedBy or [])}
        except Exception:
            return set()

    for e in errs:
        rule, msg = e["rule"], e["msg"]
        iid = e["id"]
        if iid in bad:
            continue
        if not iid and any(h in msg for h in PARSE_HINTS):
            if bad:
                continue  # follow-on message of a malformed line already reported
        if "UniquePropertySetNames" in rule:
            names = _dup_pset_names(model, iid)
            key = ("dup", iid)
            row = (ent(iid),
                   f"IFC schema error: property set {', '.join(names)} appears more than once on this element." if names else
                   "IFC schema error: a property set appears more than once on this element.",
                   "Please check the property sets file and the export settings so that each property set is exported only once, then export again and run the tool again.")
        elif "CorrectPredefinedType" in rule:
            key = ("udef", iid)
            row = (ent(iid),
                   "IFC schema error: PredefinedType is USERDEFINED but the user-defined type value (ObjectType / ElementType) is missing.",
                   "Please check the USERDEFINED setting of this element and its type, fill in the user-defined type value, then export again and run the tool again.")
        elif "CorrectTypeAssigned" in rule or "CorrectStyleAssigned" in rule:
            if type_of(iid) & bad:
                continue  # the type line itself is malformed: reported there
            key = ("type", iid)
            row = (ent(iid),
                   "IFC schema error: this element is linked to a type of a different kind.",
                   "Please check the export settings of this element and its type (Export to IFC As / Export Type to IFC As) so that both export as the same kind, then export again and run the tool again.")
        elif any(h in msg for h in PARSE_HINTS) or msg.startswith("With inverse"):
            key = ("parse", iid)
            row = (ent(iid) if iid else e["inst"][:80],
                   "IFC schema error: this element is not written in a valid IFC4 form.",
                   "Please check this element and its export settings, " + AGAIN)
        else:
            key = ("gen", iid, rule)
            row = (ent(iid) if iid else "",
                   f"IFC schema error: {rule or msg}",
                   "Please check this element in the authoring tool and export again.")
        if key in seen:
            continue
        seen.add(key)
        rows.append(row)
    # empty values (blanked in the check copy, so found from the text)
    for m in re.finditer(rb"#(\d+)\s*=\s*IFCPROPERTYSINGLEVALUE\('((?:[^']|'')*)'[^;]*?IFC[A-Z0-9_]+\(\s*\)", data):
        pid = int(m.group(1))
        pname = m.group(2).decode("utf-8", "replace")
        owners = []
        psn = "no property set"
        try:
            p = model.by_id(pid)
            for ps in model.get_inverse(p):
                if ps.is_a("IfcPropertySet"):
                    for rel in ps.DefinesOccurrence or []:
                        owners += [ent(o.id()) for o in rel.RelatedObjects]
                    for t in getattr(ps, "DefinesType", []) or []:
                        owners.append(ent(t.id()))
                    psn = ps.Name
        except Exception:
            psn = "?"
        rows.append(("; ".join(owners) or f"#{pid}",
                     f"IFC schema error: property \"{pname}\" in \"{psn}\" has no value.",
                     "Check what the TS modelling notes say for this property. If it should be unset: make sure the property is not exported "
                     "(remove it from the property sets file, or delete the parameter before export). If it should have a value: check that "
                     "the value is filled in correctly in Revit before export. Then export again and run the tool again."))
    return rows


def _dup_pset_names(model, iid):
    try:
        e = model.by_id(iid)
        c = collections.Counter(r.RelatingPropertyDefinition.Name for r in e.IsDefinedBy
                                if r.is_a("IfcRelDefinesByProperties"))
        return [f'"{k}"' for k, v in c.items() if v > 1]
    except Exception:
        return []


# ------------------------------------------------------------------ before/after integrity check
# Plain helpers only: ifcopenshell.util.element needs numpy, which the browser build does not load.


def _first(rels, attr):
    for r in rels or []:
        return getattr(r, attr, None)
    return None


def _type_of(o):
    return _first(getattr(o, "IsTypedBy", None), "RelatingType")


def _container(o):
    return _first(getattr(o, "ContainedInStructure", None), "RelatingStructure")


def _parent(o):
    return _first(getattr(o, "Decomposes", None), "RelatingObject") or _first(getattr(o, "Nests", None), "RelatingObject")


def _psets(o):
    """Property sets and quantities as seen on the object: the type's sets, overridden by the object's own."""
    out = {}
    t = _type_of(o) if not o.is_a("IfcTypeObject") else None
    sources = []
    if t is not None:
        sources += [d for d in (getattr(t, "HasPropertySets", None) or [])]
    if o.is_a("IfcTypeObject"):
        sources += [d for d in (getattr(o, "HasPropertySets", None) or [])]
    for r in getattr(o, "IsDefinedBy", None) or []:
        if r.is_a("IfcRelDefinesByProperties"):
            d = r.RelatingPropertyDefinition
            sources += list(d) if isinstance(d, (list, tuple)) else [d]
    for d in sources:
        items = getattr(d, "HasProperties", None) or getattr(d, "Quantities", None) or []
        props = out.setdefault(getattr(d, "Name", None) or d.is_a(), {})
        for it in items:
            props[getattr(it, "Name", None)] = _deep(it)
    return tuple(sorted((k, tuple(sorted(v.items(), key=lambda kv: str(kv[0])))) for k, v in out.items()))


def _mats(o):
    out = []
    for r in getattr(o, "HasAssociations", None) or []:
        if r.is_a("IfcRelAssociatesMaterial"):
            out.append(_deep(r.RelatingMaterial))
    return tuple(sorted(out, key=str))


def _shape(p):
    r = getattr(p, "Representation", None)
    if r is None:
        return None
    out = []
    for rep in r.Representations or []:
        out.append((rep.RepresentationIdentifier, rep.RepresentationType, len(rep.Items or []),
                    tuple(sorted(i.is_a() for i in rep.Items or []))))
    return tuple(sorted(out, key=str))


def _deep(v, depth=0):
    """Plain, comparable form of an attribute value, following references (no numpy needed)."""
    if depth > 40:
        return "..."
    if isinstance(v, ifcopenshell.entity_instance):
        try:
            return (v.is_a(),) + tuple(_deep(x, depth + 1) for x in v)
        except Exception:
            return (v.is_a(), "?")
    if isinstance(v, (list, tuple)):
        return tuple(_deep(x, depth + 1) for x in v)
    if isinstance(v, float):
        return round(v, 9)
    return v


def _place(p):
    pl = getattr(p, "ObjectPlacement", None)
    return None if pl is None else _deep(pl)


def _gid(x):
    return getattr(x, "GlobalId", None) if x is not None else None



def _raw(text, iid):
    try:
        return re.sub(rb"\s+", b"", text.record(iid))
    except Exception:
        return None


def snapshot(model, text):
    """What each object and type carries that a repair must not lose or change by accident.
    An element whose line cannot be read (malformed export) is compared by its raw line instead."""
    objs, types = {}, {}
    for o in model.by_type("IfcObject"):
        try:
            objs[o.GlobalId] = _snap_obj(o)
        except Exception:
            objs["#%d" % o.id()] = {"class": "unreadable element", "name": "#%d" % o.id(), "raw": _raw(text, o.id())}
    for t in model.by_type("IfcTypeObject"):
        try:
            types[t.GlobalId] = {"class": t.is_a(), "name": t.Name, "psets": _psets(t), "materials": _mats(t)}
        except Exception:
            types["#%d" % t.id()] = {"class": "unreadable type", "name": "#%d" % t.id(), "psets": _raw(text, t.id()), "materials": None}
    return objs, types


def _snap_obj(o):
        t = _type_of(o)
        return {
            "class": o.is_a(),
            "name": o.Name,
            "objecttype": getattr(o, "ObjectType", None),
            "predefined": getattr(o, "PredefinedType", None),
            "container": _gid(_container(o)),
            "parent": _gid(_parent(o)),
            "groups": tuple(sorted(r.RelatingGroup.GlobalId for r in getattr(o, "HasAssignments", []) or []
                                   if r.is_a("IfcRelAssignsToGroup"))),
            "type_name": t.Name if t is not None else None,
            "type_class": t.is_a() if t is not None else None,
            "psets": _psets(o),
            "materials": _mats(o),
            "shape": _shape(o) if o.is_a("IfcProduct") else None,
            "place": _place(o) if o.is_a("IfcProduct") else None,
        }


def integrity_diff(before_model, after_model, removed_ids, before_text=None, after_text=None):
    """Compare before and after. Allowed: objects/types removed by the plan (B, C cleanup),
    space boundaries removed by C, and a type changing class (D). Returns a list of problems."""
    removed_g = set()
    for iid in removed_ids:
        try:
            removed_g.add("#%d" % iid)
            g = getattr(before_model.by_id(iid), "GlobalId", None)
            if g:
                removed_g.add(g)
        except Exception:
            pass
    ob, tb = snapshot(before_model, before_text)
    oa, ta = snapshot(after_model, after_text)
    probs = []
    # removals are checked on their own merits, not trusted because they were planned:
    # only an element with no shape may go - an empty container (B) or a part of one being removed
    for iid in removed_ids:
        try:
            e = before_model.by_id(iid)
        except Exception:
            continue
        if not e.is_a("IfcObject"):
            continue
        if not e.is_a("IfcProduct") or e.Representation is not None:
            probs.append(f"{e.is_a()} '{getattr(e, 'Name', '')}' ({getattr(e, 'GlobalId', iid)}) would be removed but it is not an empty element")
            continue
        parent = _parent(e)
        if not (any(e.is_a(c) for c in CONTAINER_CLASSES) or (parent is not None and parent.id() in removed_ids)):
            probs.append(f"{e.is_a()} '{e.Name}' ({e.GlobalId}) would be removed but it is not an empty container or part of one")
    for g, b in ob.items():
        if g in removed_g:
            if g in oa:
                probs.append(f"{b['class']} {g} should have been removed but is still there")
            continue
        a = oa.get(g)
        if a is None:
            probs.append(f"{b['class']} '{b['name']}' ({g}) was lost")
            continue
        for k in b:
            if k == "type_class":
                continue          # D changes the type's class on purpose
            if a[k] != b[k]:
                probs.append(f"{b['class']} '{b['name']}' ({g}): {k} changed")
    for g in oa:
        if g not in ob:
            probs.append(f"{oa[g]['class']} {g} appeared after repair")
    for g, b in tb.items():
        if g in removed_g:
            continue
        a = ta.get(g)
        if a is None:
            probs.append(f"type {b['class']} '{b['name']}' ({g}) was lost")
            continue
        for k in ("name", "psets", "materials"):
            if a[k] != b[k]:
                probs.append(f"type {b['class']} '{b['name']}' ({g}): {k} changed")
    return probs


# ------------------------------------------------------------------ main entry

def _schema_of(data: bytes):
    m = re.search(rb"FILE_SCHEMA\s*\(\s*\(\s*'([^']*)'", data[:5000])
    return m.group(1).decode().upper() if m else None


def process(data: bytes, name: str, repair: bool = True, tmpdir: str = None):
    """Returns dict: status, output (bytes or None), manual_rows, log, counts."""
    tmpdir = tmpdir or tempfile.mkdtemp()
    t0 = time.time()
    res = {"file": name, "status": None, "output": None, "manual": [], "log": [], "before": 0, "after": None,
           "counts": {}, "seconds": 0}
    schema = _schema_of(data)
    if schema != "IFC4":
        res["status"] = "not_ifc4"
        res["manual"] = [("", "This file is not IFC4, so it was not checked.",
                          "Export the model again as IFC4, then run the tool again.")]
        return res
    try:
        path = os.path.join(tmpdir, "orig.ifc")
        with open(path, "wb") as fh:
            fh.write(data)
        model = ifcopenshell.open(path)
        text = StepText(data)
    except Exception:
        res["status"] = "cannot_open"
        res["manual"] = [("", "This file could not be opened. It may be damaged or incomplete.",
                          "Export the model again, then run the tool again.")]
        return res

    before, crash1 = full_check(data, tmpdir)
    res["before"] = len(before)
    if crash1:
        # the IFC4 check did not finish: never repair or call the file clean on a partial check
        res["status"] = "check_incomplete"
        res["after"] = None
        res["crash"] = crash1
        res["manual"] = [("", "The IFC4 check could not finish for this file, so it was not checked fully and not repaired.",
                          "Please contact the BCA team with this file.")]
        res["seconds"] = round(time.time() - t0, 2)
        return res
    bad_ids = {e["id"] for e in before if e["id"] and any(h in e["msg"] for h in ("Expected ", "Index ", "enumeration literal", "Invalid attribute"))}

    plan = Plan(model, text)
    counts = {}
    for code, fn in (("B", plan.plan_B), ("C", plan.plan_C), ("D", lambda: plan.plan_D(before, bad_ids)), ("A", plan.plan_A)):
        snap = plan.snapshot()
        try:
            counts[code] = fn()
        except Exception as ex:
            plan.restore(snap)   # a step that fails leaves nothing behind
            counts[code] = 0
            plan.problems.append(("plan " + code, "", str(ex)[:200]))
    res["counts"] = counts
    changed = any(counts.values())

    final_errs = before
    final_model = model
    final_data = data
    if repair and changed:
        try:
            new = plan.build()
            after, crash2 = full_check(new, tmpdir)
            if crash2:
                raise RuntimeError("the IFC4 check of the repaired file did not finish: " + crash2)
            new_sigs = {_sig(e) for e in after} - {_sig(e) for e in before}
            if new_sigs:
                res["status"] = "rolled_back"
                res["rollback_reason"] = [list(s) for s in list(new_sigs)[:5]]
            else:
                p2 = os.path.join(tmpdir, "new.ifc")
                with open(p2, "wb") as fh:
                    fh.write(new)
                new_model = ifcopenshell.open(p2)
                probs = integrity_diff(model, new_model, plan.delete, text, StepText(new))
                res["integrity_checked"] = True
                if probs:
                    raise RuntimeError("before/after check: " + "; ".join(probs[:5]) +
                                       (f" (+{len(probs) - 5} more)" if len(probs) > 5 else ""))
                # only now, with every step passed, is the repaired file accepted
                res["status"] = "repaired"
                res["output"] = new
                final_errs, final_data, final_model = after, new, new_model
        except Exception as ex:
            res["status"] = "rolled_back"
            res["output"] = None
            res["rollback_reason"] = [str(ex)[:200]]
    else:
        res["status"] = "no_repair_needed" if not changed else "check_only"
    res["after"] = len(final_errs)
    res["log"] = plan.log if res["status"] in ("repaired", "check_only") else []
    res["planned"] = plan.log
    res["problems"] = plan.problems
    rows = classify(final_errs, final_model, final_data)
    if res["status"] == "rolled_back":
        rows.insert(0, ("", "The tool could not repair this file safely, so it was left unchanged.",
                        "Fix the items listed for this file, export again, then run the tool again."))
    res["manual"] = rows
    res["crash"] = crash1
    res["seconds"] = round(time.time() - t0, 2)
    del model, final_model, text, plan
    gc.collect()
    return res
