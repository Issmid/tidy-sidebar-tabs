bl_info = {
    "name": "Tidy Sidebar Tabs",
    "author": "Claude for Boby",
    "version": (1, 3, 0),
    "blender": (3, 0, 0),
    "location": "Preferences > Add-ons > Tidy Sidebar Tabs",
    "description": "Merge the many sidebar (N-panel) tabs from other add-ons into a few tidy groups",
    "category": "Interface",
}

import hashlib
import sys
import traceback

import bpy
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, IntProperty, StringProperty
from bpy.types import AddonPreferences, Operator, PropertyGroup

ADDON_ID = __name__

# Editors whose sidebar (N-panel) tabs can be tidied.
SPACES = [
    ("VIEW_3D", "3D Viewport", ""),
    ("NODE_EDITOR", "Node Editors", ""),
    ("IMAGE_EDITOR", "Image Editor", ""),
    ("SEQUENCE_EDITOR", "Video Sequencer", ""),
    ("CLIP_EDITOR", "Movie Clip Editor", ""),
]

_orig = {}          # panel class -> its original bl_category
_headers = {}       # (space, group, original tab) -> our header panel class
_searches = {}      # (space, group) -> our search-box panel class
_present = set()    # {(space, category)} tabs currently provided by add-ons
_counts = {}        # {(space, category)} -> number of top-level panels in it
_info = {}          # {(space, category)} -> {"addons": set, "panels": set} (for search)
_suspend = False    # True while we set properties from code (skip update callbacks)
_pending = False    # an apply is already scheduled
_target_cache = []  # enum items must stay alive after the callback returns


# ----------------------------------------------------------------------------
# Panel discovery
# ----------------------------------------------------------------------------

def _prefs(context=None):
    ctx = context or bpy.context
    addon = ctx.preferences.addons.get(ADDON_ID)
    return addon.preferences if addon else None


def _idname(cls):
    return getattr(cls, "bl_idname", "") or cls.__name__


def _registered(cls):
    try:
        return bpy.types.Panel.bl_rna_get_subclass_py(_idname(cls)) is cls
    except Exception:
        return hasattr(cls, "bl_rna")


def _all_panel_classes():
    out, seen = [], set()

    def walk(base):
        for sub in base.__subclasses__():
            if sub not in seen:
                seen.add(sub)
                out.append(sub)
                walk(sub)

    walk(bpy.types.Panel)
    return out


def _registered_panels():
    return [c for c in _all_panel_classes() if _registered(c)]


def _sidebar_panels(space, allp):
    """Top-level add-on panels that live in a sidebar tab of `space`.

    Panels we nested under one of our own headers still count as top-level.
    """
    hdr_ids = {h.bl_idname for h in _headers.values()}
    res = []
    for cls in allp:
        if getattr(cls, "bl_space_type", None) != space:
            continue
        if getattr(cls, "bl_region_type", None) != "UI":
            continue
        parent = getattr(cls, "bl_parent_id", "")
        if parent and parent not in hdr_ids:
            continue
        if not getattr(cls, "bl_category", ""):
            continue
        mod = getattr(cls, "__module__", "") or ""
        if mod.startswith("bl_ui") or mod == __name__:
            continue  # built-in Blender panels (Item / Tool / View ...) and our headers
        res.append(cls)
    return res


def _family(parent, allp):
    """The panel plus all its sub-panels (they must move together)."""
    fam = [parent]
    ids = {_idname(parent)}
    grew = True
    while grew:
        grew = False
        for c in allp:
            if c not in fam and getattr(c, "bl_parent_id", "") in ids:
                fam.append(c)
                ids.add(_idname(c))
                grew = True
    return fam


def _addon_name(cls):
    """Best-effort human name of the add-on that owns a panel class."""
    parts = (getattr(cls, "__module__", "") or "").split(".")
    if parts[0] == "bl_ext" and len(parts) >= 3:
        pkg, fallback = ".".join(parts[:3]), parts[2]
    else:
        pkg, fallback = parts[0], parts[0]
    info = getattr(sys.modules.get(pkg), "bl_info", None)
    if isinstance(info, dict) and info.get("name"):
        return str(info["name"])
    return fallback.replace("_", " ")


# ----------------------------------------------------------------------------
# Groups
# ----------------------------------------------------------------------------

def _group_map(p):
    """{target identifier: tab name} for every group."""
    return {str(g.uid): ((g.name or "").strip() or "Group %d" % g.uid) for g in p.groups}


def _ensure_groups(p):
    """First run (or upgrade from v1.1): create the groups from the old A / B names."""
    global _suspend
    if p.groups_ready:
        return
    _suspend = True
    try:
        if len(p.groups) == 0:
            for uid, name in ((1, p.group_a), (2, p.group_b)):
                g = p.groups.add()
                g.uid = uid
                g.name = (name or "").strip() or "Group %d" % uid
            p.next_uid = max(p.next_uid, 3)
        p.groups_ready = True
    finally:
        _suspend = False


# ----------------------------------------------------------------------------
# Header panels (one collapsible header per original tab)
# ----------------------------------------------------------------------------

_CHARS = "0123456789abcdefghijklmnopqrstuvwxyz"


def _order_key(name):
    """Stable alphabetical sort key for bl_order (first 5 letters/digits)."""
    s = [ch for ch in name.lower() if ch in _CHARS][:5]
    val = 0
    for i in range(5):
        val = val * 37 + ((_CHARS.index(s[i]) + 1) if i < len(s) else 0)
    return val


def _hay_matches(hay, needle):
    return all(word in hay for word in (needle or "").lower().split())


def _search_text(context):
    wm = getattr(context, "window_manager", None)
    return getattr(wm, "tidy_search", "") if wm is not None else ""


def _header_poll(cls, context):
    # Search box in the sidebar: hide headers that do not match.
    needle = _search_text(context)
    if needle and not _hay_matches(getattr(cls, "_tidy_hay", ""), needle):
        return False
    # Hide the header when none of the panels inside it would be shown.
    kids = getattr(cls, "_tidy_children", None)
    if not kids:
        return True
    for c in kids:
        poll = getattr(c, "poll", None)
        try:
            if poll is None or poll(context):
                return True
        except Exception:
            return True
    return False


def _header_draw(self, context):
    pass


def _make_header(key):
    space, group, tab = key
    idname = "TIDY_PT_" + hashlib.md5(repr(key).encode("utf-8")).hexdigest()[:16]
    ns = {
        "bl_idname": idname,
        "bl_label": tab,
        "bl_space_type": space,
        "bl_region_type": "UI",
        "bl_category": group,
        "bl_options": {"DEFAULT_CLOSED"},
        "bl_order": _order_key(tab),
        "draw": _header_draw,
        "poll": classmethod(_header_poll),
        "_tidy_children": [],
        "_tidy_hay": tab.lower(),
        "__module__": __name__,
    }
    return type(idname, (bpy.types.Panel,), ns)


def _search_draw(self, context):
    wm = context.window_manager
    layout = self.layout
    row = layout.row(align=True)
    row.prop(wm, "tidy_search", text="", icon="VIEWZOOM")
    needle = wm.tidy_search
    if needle:
        row.operator("tidy.clear_search", text="", icon="X")
        space, group = self._tidy_key
        mine = [h for k, h in _headers.items() if k[0] == space and k[1] == group]
        shown = sum(1 for h in mine if _hay_matches(getattr(h, "_tidy_hay", ""), needle))
        layout.label(text="%d of %d add-ons match" % (shown, len(mine)))


def _make_search(key):
    space, group = key
    idname = "TIDY_PT_search_" + hashlib.md5(repr(key).encode("utf-8")).hexdigest()[:12]
    ns = {
        "bl_idname": idname,
        "bl_label": "Search",
        "bl_space_type": space,
        "bl_region_type": "UI",
        "bl_category": group,
        "bl_options": {"HIDE_HEADER"},
        "bl_order": 0,                      # always first in the tab
        "draw": _search_draw,
        "_tidy_key": key,
        "__module__": __name__,
    }
    return type(idname, (bpy.types.Panel,), ns)


def _sync_searches():
    """One search box on top of every group tab that has headers; drop unused ones."""
    wanted = {(k[0], k[1]) for k in _headers}
    for key in sorted(wanted):
        cls = _searches.get(key)
        if cls is not None and _registered(cls):
            continue
        cls = _make_search(key)
        try:
            bpy.utils.register_class(cls)
            _searches[key] = cls
        except Exception:
            traceback.print_exc()
    for key, cls in list(_searches.items()):
        if key in wanted:
            continue
        try:
            if _registered(cls):
                bpy.utils.unregister_class(cls)
        except Exception:
            traceback.print_exc()
        del _searches[key]


def _ensure_header(key):
    hdr = _headers.get(key)
    if hdr is not None and _registered(hdr):
        return hdr
    hdr = _make_header(key)
    try:
        bpy.utils.register_class(hdr)
    except Exception:
        traceback.print_exc()
        return None
    _headers[key] = hdr
    return hdr


def _refresh_headers(want, allp):
    """Update each header's child list / search text and remove headers nobody uses."""
    used = {}
    for cls, (_cat, key) in want.items():
        hdr = _headers.get(key) if key else None
        if hdr is not None and getattr(cls, "bl_parent_id", "") == hdr.bl_idname:
            used.setdefault(key, []).append(cls)
    still_registered = None
    for key, hdr in list(_headers.items()):
        kids = used.get(key)
        if kids:
            hdr._tidy_children = kids
            words = [key[2]]
            for kid in kids:
                words.append(_addon_name(kid))
                for member in _family(kid, allp):
                    words.append(getattr(member, "bl_label", "") or "")
            hdr._tidy_hay = " ".join(words).lower()
            continue
        if still_registered is None:
            still_registered = _registered_panels()
        if any(getattr(c, "bl_parent_id", "") == hdr.bl_idname for c in still_registered):
            continue  # something is still inside, leave it alone
        try:
            if _registered(hdr):
                bpy.utils.unregister_class(hdr)
        except Exception:
            traceback.print_exc()
        del _headers[key]


# ----------------------------------------------------------------------------
# Moving panels
# ----------------------------------------------------------------------------

def _reposition(cls, category, parent_id, allp):
    fam = _family(cls, allp)
    done = []
    try:
        for c in reversed(fam):          # children first
            bpy.utils.unregister_class(c)
            done.append(c)
    except Exception:
        traceback.print_exc()
        for c in reversed(done):         # roll back
            try:
                bpy.utils.register_class(c)
            except Exception:
                traceback.print_exc()
        return False

    old_cat = cls.bl_category
    old_parent = getattr(cls, "bl_parent_id", "")
    cls.bl_category = category
    cls.bl_parent_id = parent_id
    ok = True
    for c in fam:                        # parent first
        try:
            bpy.utils.register_class(c)
        except Exception:
            traceback.print_exc()
            ok = False
    if not ok:
        cls.bl_category = old_cat
        cls.bl_parent_id = old_parent
        for c in fam:
            try:
                if not _registered(c):
                    bpy.utils.register_class(c)
            except Exception:
                traceback.print_exc()
    return ok


def _redraw_all():
    try:
        for win in bpy.context.window_manager.windows:
            for area in win.screen.areas:
                area.tag_redraw()
    except Exception:
        pass


def apply_rules(context=None):
    """Move every panel to the tab its rule asks for. Returns moved count."""
    p = _prefs(context)
    if p is None:
        return 0
    rule_map = {(r.space, r.category): r.target for r in p.rules}
    gmap = _group_map(p)
    nested = getattr(p, "style", "NESTED") == "NESTED"
    allp = _registered_panels()

    items = []
    for space, _label, _desc in SPACES:
        for cls in _sidebar_panels(space, allp):
            orig = _orig.setdefault(cls, cls.bl_category)
            items.append((space, cls, orig))

    want = {}       # cls -> (category, header key or None)
    needed = set()
    for space, cls, orig in items:
        group = gmap.get(rule_map.get((space, orig), "KEEP"))   # unknown / KEEP -> None
        if group is None:
            want[cls] = (orig, None)
        else:
            key = (space, group, orig) if nested else None
            if key:
                needed.add(key)
            want[cls] = (group, key)

    for key in sorted(needed, key=lambda k: (k[0], k[1], k[2].lower())):
        _ensure_header(key)

    moved = 0
    for space, cls, orig in items:
        category, key = want[cls]
        hdr = _headers.get(key) if key else None
        parent_id = hdr.bl_idname if hdr is not None else ""
        if cls.bl_category != category or getattr(cls, "bl_parent_id", "") != parent_id:
            if _reposition(cls, category, parent_id, allp):
                moved += 1

    _refresh_headers(want, allp)
    _sync_searches()
    _redraw_all()
    return moved


def rescan(p):
    """Find all sidebar tabs and add a (KEEP) rule for every new one."""
    global _suspend
    _ensure_groups(p)
    _present.clear()
    _counts.clear()
    _info.clear()
    allp = _registered_panels()
    for space, _label, _desc in SPACES:
        for cls in _sidebar_panels(space, allp):
            orig = _orig.setdefault(cls, cls.bl_category)
            key = (space, orig)
            _present.add(key)
            _counts[key] = _counts.get(key, 0) + 1
            info = _info.setdefault(key, {"addons": set(), "panels": set()})
            info["addons"].add(_addon_name(cls))
            info["panels"].add(getattr(cls, "bl_label", "") or "")
    existing = {(r.space, r.category) for r in p.rules}
    _suspend = True
    try:
        for key in sorted(_present - existing, key=lambda k: (k[0], k[1].lower())):
            r = p.rules.add()
            r.space, r.category = key
            r.target = "KEEP"
    finally:
        _suspend = False


def restore_all():
    allp = _registered_panels()
    for cls, orig in list(_orig.items()):
        try:
            if _registered(cls) and (cls.bl_category != orig or getattr(cls, "bl_parent_id", "")):
                _reposition(cls, orig, "", allp)
        except Exception:
            traceback.print_exc()
    for key, hdr in list(_headers.items()):
        try:
            if _registered(hdr):
                bpy.utils.unregister_class(hdr)
        except Exception:
            traceback.print_exc()
    _headers.clear()
    _sync_searches()          # no headers left -> removes every search panel
    _orig.clear()


def _schedule_apply():
    global _pending
    if _pending:
        return
    _pending = True

    def run():
        global _pending
        _pending = False
        try:
            apply_rules()
        except Exception:
            traceback.print_exc()
        return None

    bpy.app.timers.register(run, first_interval=0.05)


def _startup():
    try:
        p = _prefs()
        if p is not None:
            rescan(p)
            apply_rules()
    except Exception:
        traceback.print_exc()
    return None


# ----------------------------------------------------------------------------
# Search
# ----------------------------------------------------------------------------

def _matches(rule, needle):
    """All words of `needle` must appear in the tab name, add-on name or a panel title."""
    needle = (needle or "").strip().lower()
    if not needle:
        return True
    key = (rule.space, rule.category)
    info = _info.get(key, {})
    hay = " ".join([rule.category] + sorted(info.get("addons", ())) + sorted(info.get("panels", ()))).lower()
    return all(word in hay for word in needle.split())


def _shown_rules(p, only_present=False):
    return [
        r for r in p.rules
        if r.space == p.space
        and _matches(r, p.filter)
        and (not only_present or (r.space, r.category) in _present)
    ]


# ----------------------------------------------------------------------------
# Properties / preferences
# ----------------------------------------------------------------------------

def _target_items(self, context):
    global _target_cache
    p = _prefs(context)
    items = [("KEEP", "Keep as is", "Leave this tab where it is", "BLANK1", 0)]
    if p is not None:
        for g in p.groups:
            name = (g.name or "").strip() or "Group %d" % g.uid
            items.append((str(g.uid), "\u2192 " + name, "Merge into the '%s' tab" % name, "TRIA_RIGHT", g.uid))
    _target_cache = items
    return _target_cache


def _on_rule_changed(self, context):
    if not _suspend:
        _schedule_apply()


def _on_group_changed(self, context):
    if not _suspend:
        _schedule_apply()


class TIDY_Rule(PropertyGroup):
    space: StringProperty()
    category: StringProperty()
    target: EnumProperty(name="Target", items=_target_items, update=_on_rule_changed)


class TIDY_Group(PropertyGroup):
    uid: IntProperty()
    name: StringProperty(name="Name", default="New Group", update=_on_group_changed)


class TIDY_Prefs(AddonPreferences):
    bl_idname = ADDON_ID

    space: EnumProperty(name="Editor", items=SPACES, default="VIEW_3D")
    style: EnumProperty(
        name="Layout",
        items=[
            ("NESTED", "Collapsible header per tab",
             "Each original tab becomes one collapsible header, its panels are inside it. "
             "Needed for the search box at the top of the sidebar tabs"),
            ("FLAT", "Flat list", "All panels in one long list"),
        ],
        default="NESTED",
        update=_on_group_changed,
    )
    filter: StringProperty(
        name="Search",
        description="Find tabs by tab name, add-on name or panel title (several words = all must match)",
        options={"TEXTEDIT_UPDATE"},
    )
    groups: CollectionProperty(type=TIDY_Group)
    next_uid: IntProperty(default=3)
    groups_ready: BoolProperty(default=False)
    rules: CollectionProperty(type=TIDY_Rule)
    # Only used once, to migrate from v1.1 (fixed groups A and B)
    group_a: StringProperty(default="All Addons")
    group_b: StringProperty(default="Rarely Used")

    def draw(self, context):
        layout = self.layout
        layout.label(text="Pick where each sidebar tab should live. Changes apply instantly.")

        layout.prop(self, "space")
        layout.prop(self, "style")
        layout.prop(self, "filter", icon="VIEWZOOM")

        gbox = layout.box()
        gbox.label(text="Groups  (each group becomes one tab in the sidebar)", icon="OUTLINER_COLLECTION")
        if not self.groups:
            gbox.label(text="Click 'Rescan & Apply' to create the default groups.", icon="INFO")
        for i, g in enumerate(self.groups):
            row = gbox.row(align=True)
            row.prop(g, "name", text="")
            op = row.operator("tidy.assign_shown", text="Put shown tabs here", icon="TRIA_DOWN")
            op.group_uid = g.uid
            op = row.operator("tidy.group_remove", text="", icon="X")
            op.index = i
        gbox.operator("tidy.group_add", icon="ADD")

        row = layout.row(align=True)
        row.operator("tidy.rescan", icon="FILE_REFRESH")
        op = row.operator("tidy.assign_shown", text="Keep shown as is")
        op.group_uid = 0
        row.operator("tidy.forget_missing", text="", icon="TRASH")

        shown = [r for r in self.rules if r.space == self.space and _matches(r, self.filter)]
        total = len([r for r in self.rules if r.space == self.space])
        box = layout.box()
        box.label(text="Showing %d of %d tabs" % (len(shown), total), icon="VIEWZOOM")
        for r in shown:
            key = (r.space, r.category)
            present = key in _present
            split = box.split(factor=0.62)
            left = split.split(factor=0.55)
            left.enabled = present
            n = _counts.get(key, 0)
            label = r.category
            if present and n > 1:
                label += "  (%d)" % n
            elif not present:
                label += "  (not loaded)"
            left.label(text=label)
            addons = sorted(_info.get(key, {}).get("addons", ()))
            if addons and not (len(addons) == 1 and addons[0].lower() == r.category.lower()):
                left.label(text=", ".join(addons))
            else:
                left.label(text="")
            split.prop(r, "target", text="")
        if not shown:
            box.label(text="Nothing matches. Try another word or click 'Rescan & Apply'.", icon="INFO")


# ----------------------------------------------------------------------------
# Operators
# ----------------------------------------------------------------------------

class TIDY_OT_rescan(Operator):
    bl_idname = "tidy.rescan"
    bl_label = "Rescan & Apply"
    bl_description = "Look for new sidebar tabs (e.g. from add-ons enabled later) and apply the rules"

    def execute(self, context):
        p = _prefs(context)
        if p is None:
            return {"CANCELLED"}
        rescan(p)
        apply_rules(context)
        return {"FINISHED"}


class TIDY_OT_assign_shown(Operator):
    bl_idname = "tidy.assign_shown"
    bl_label = "Put Shown Tabs Here"
    bl_description = "Send every tab currently shown in the list (respects the search box) to this group"

    group_uid: IntProperty(description="0 = keep as is")

    def execute(self, context):
        global _suspend
        p = _prefs(context)
        if p is None:
            return {"CANCELLED"}
        target = "KEEP"
        if self.group_uid:
            if not any(g.uid == self.group_uid for g in p.groups):
                return {"CANCELLED"}
            target = str(self.group_uid)
        _suspend = True
        try:
            for r in _shown_rules(p, only_present=True):
                r.target = target
        finally:
            _suspend = False
        apply_rules(context)
        return {"FINISHED"}


class TIDY_OT_group_add(Operator):
    bl_idname = "tidy.group_add"
    bl_label = "Add Group"
    bl_description = "Add another group (another sidebar tab that tabs can be merged into)"

    def execute(self, context):
        global _suspend
        p = _prefs(context)
        if p is None:
            return {"CANCELLED"}
        _ensure_groups(p)
        _suspend = True
        try:
            g = p.groups.add()
            g.uid = p.next_uid
            p.next_uid += 1
            g.name = "Group %d" % len(p.groups)
        finally:
            _suspend = False
        return {"FINISHED"}


class TIDY_OT_group_remove(Operator):
    bl_idname = "tidy.group_remove"
    bl_label = "Remove Group"
    bl_description = "Remove this group; tabs that were in it go back to where they came from"

    index: IntProperty()

    def execute(self, context):
        global _suspend
        p = _prefs(context)
        if p is None or not (0 <= self.index < len(p.groups)):
            return {"CANCELLED"}
        uid = str(p.groups[self.index].uid)
        _suspend = True
        try:
            for r in p.rules:
                if r.target == uid:
                    r.target = "KEEP"
            p.groups.remove(self.index)
        finally:
            _suspend = False
        apply_rules(context)
        return {"FINISHED"}


class TIDY_OT_clear_search(Operator):
    bl_idname = "tidy.clear_search"
    bl_label = "Clear Search"
    bl_description = "Clear the sidebar search"

    def execute(self, context):
        context.window_manager.tidy_search = ""
        _redraw_all()
        return {"FINISHED"}


class TIDY_OT_forget_missing(Operator):
    bl_idname = "tidy.forget_missing"
    bl_label = "Forget Unloaded Tabs"
    bl_description = "Remove saved rules for tabs whose add-on is not currently enabled"

    def execute(self, context):
        p = _prefs(context)
        if p is None:
            return {"CANCELLED"}
        for i in range(len(p.rules) - 1, -1, -1):
            r = p.rules[i]
            if (r.space, r.category) not in _present:
                p.rules.remove(i)
        return {"FINISHED"}


classes = (
    TIDY_Rule, TIDY_Group, TIDY_Prefs,
    TIDY_OT_rescan, TIDY_OT_assign_shown, TIDY_OT_group_add, TIDY_OT_group_remove,
    TIDY_OT_forget_missing, TIDY_OT_clear_search,
)


def _on_search_changed(self, context):
    _redraw_all()


def register():
    for c in classes:
        bpy.utils.register_class(c)
    bpy.types.WindowManager.tidy_search = StringProperty(
        name="Search",
        description="Filter the add-ons in the merged sidebar tabs (name of the tab, add-on or panel)",
        options={"TEXTEDIT_UPDATE"},
        update=_on_search_changed,
    )
    # Wait until every other add-on has registered its panels.
    bpy.app.timers.register(_startup, first_interval=3.0, persistent=True)


def unregister():
    if bpy.app.timers.is_registered(_startup):
        bpy.app.timers.unregister(_startup)
    try:
        restore_all()
    except Exception:
        traceback.print_exc()
    try:
        del bpy.types.WindowManager.tidy_search
    except Exception:
        pass
    for c in reversed(classes):
        bpy.utils.unregister_class(c)


if __name__ == "__main__":
    register()
