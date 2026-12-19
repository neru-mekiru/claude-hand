// akari-hand: a second "hand" in Hyprland. Clicks, scrolling and keys at any point on screen,
// while the user's real cursor stays where it is.
//
// How: find the surface under the point (with the same hit test the mouse uses) and send events DIRECTLY
// to the wl_pointer/wl_keyboard of that surface's client only (enter → events → leave), without touching
// the seat focus (m_state.keyboardFocus/pointerFocus). The user's window gets neither leave nor enter:
// while the hand types into Antigravity, the user keeps typing and clicking in their own window.
// The old "borrow the seat focus and give it back" path is kept only for when the target is the same client
// the user is in right now (a second window of the same Zen), and for XWayland windows.
//
// hyprctl hand where X Y                 — what is under the point (for debugging)
// hyprctl hand click X Y [left|right|middle] [N]   — click (N=2 for a double click)
// hyprctl hand drag X1 Y1 X2 Y2 [btn] [steps]
// hyprctl hand scroll X Y DX DY          — scroll in wheel "clicks" (DY>0 is down)
// hyprctl hand key [@X,Y|@focus|@last] COMBO  — ctrl+shift+t, Return, alt+F4 … to the window of the last click (or at a point / the focused one)
// hyprctl hand type [@X,Y|@focus|@last] TEXT — text to the same target; layouts come from xkb (Cyrillic too), a missing character is an error
// hyprctl hand forget                    — forget the last-click window (keys then go to the focused window)
// Coordinates are Hyprland logical coordinates (as in hyprctl cursorpos).

#define WLR_USE_UNSTABLE
#include <hyprland/src/plugins/PluginAPI.hpp>
#include <hyprland/src/ipc/s1/S1.hpp>
#include <hyprland/src/managers/SeatManager.hpp>
#include <hyprland/src/managers/input/InputManager.hpp>
#include <hyprland/src/desktop/state/ViewState.hpp>
#include <hyprland/src/desktop/state/ViewHitTester.hpp>
#include <hyprland/src/desktop/view/window/Window.hpp>
#include <hyprland/src/desktop/view/LayerSurface.hpp>
#include <hyprland/src/desktop/view/WLSurface.hpp>
#include <hyprland/src/state/MonitorState.hpp>
#include <hyprland/src/output/Monitor.hpp>
#include <hyprland/src/devices/IKeyboard.hpp>
#include <hyprland/src/protocols/core/Compositor.hpp>
#include <hyprland/src/helpers/time/Time.hpp>
#include <hyprland/src/managers/SessionLockManager.hpp>
#include <hyprland/src/protocols/core/Seat.hpp>
#include <hyprland/src/xwayland/XWayland.hpp>

#include <linux/input-event-codes.h>
#include <xkbcommon/xkbcommon.h>

#include <sstream>
#include <format>
#include <vector>
#include <string>

inline HANDLE                           PHANDLE = nullptr;
inline SP<IPC::Socket1::SCommand>       g_cmd;
inline WP<CWLSurfaceResource>           g_lastKbTarget; // window of the last click: key/type go there
inline std::string                      g_lastWhat;     // its description ("window kitty — title")

struct STarget {
    SP<CWLSurfaceResource> surf;        // where pointer events go
    SP<CWLSurfaceResource> kbSurf;      // where keyboard events go (root surface of the window/layer)
    Vector2D               local;
    std::string            what;
};

static uint32_t nowMs() {
    return (uint32_t)Time::millis(Time::steadyNow());
}

static PHLMONITOR monitorAt(const Vector2D& p) {
    for (auto const& m : State::monitorState()->monitors()) {
        if (m && m->logicalBox().containsPoint(p))
            return m;
    }
    return nullptr;
}

static STarget findTarget(const Vector2D& p) {
    STarget t;
    auto    mon = monitorAt(p);
    if (!mon) {
        t.what = "no monitor at this point";
        return t;
    }
    auto  ht = Desktop::viewState()->hitTest();
    PHLLS ls;
    // 1) layer popups, 2) overlay and top, 3) windows, 4) bottom and background: same order as the mouse
    if (auto s = ht.layerPopupSurfaceAt(p, mon, &t.local, &ls)) {
        t.surf = s;
        t.kbSurf = ls ? ls->wlSurface()->resource() : s;
        t.what = std::format("layer-popup {}", ls ? ls->m_namespace : "?");
        return t;
    }
    for (int layer : {3, 2}) {
        if (auto s = ht.layerSurfaceAt(p, &mon->m_layerSurfaceLayers[layer], &t.local, &ls)) {
            t.surf = s;
            t.kbSurf = ls ? ls->wlSurface()->resource() : s;
            t.what = std::format("layer {}", ls ? ls->m_namespace : "?");
            return t;
        }
    }
    const uint16_t props = Desktop::View::RESERVED_EXTENTS | Desktop::View::INPUT_EXTENTS | Desktop::View::ALLOW_FLOATING;
    if (auto w = ht.windowAt(p, props)) {
        Vector2D local;
        // windowSurfaceAt fails an assertion for XWayland windows (Hyprland's mouse has its own path for them):
        // take the window's root surface and let the X server route the event to its own windows
        const bool x11 = w->backend().type() == Desktop::View::eBackendType::WINDOW_BACKEND_X11;
        SP<CWLSurfaceResource> s;
        if (x11) {
            s = w->backend().surface();
            if (s)
                local = ht.surfaceLocalAt(p, w, s);
        } else
            s = ht.windowSurfaceAt(p, w, local);
        if (s) {
            t.surf = s;
            t.local = local;
            t.kbSurf = w->wlSurface() ? w->wlSurface()->resource() : s;
            t.what = std::format("window {} — {}", w->metadata().appID(), w->metadata().title());
            return t;
        }
        t.what = std::format("window border {}", w->metadata().appID());
        return t;
    }
    for (int layer : {1, 0}) {
        if (auto s = ht.layerSurfaceAt(p, &mon->m_layerSurfaceLayers[layer], &t.local, &ls)) {
            t.surf = s;
            t.kbSurf = ls ? ls->wlSurface()->resource() : s;
            t.what = std::format("layer {}", ls ? ls->m_namespace : "?");
            return t;
        }
    }
    t.what = "nothing";
    return t;
}

// ---------- direct delivery: wl_keyboard / wl_pointer resources of a single client

static bool isXWayland(wl_client* c) {
#ifndef NO_XWAYLAND
    return g_pXWayland && g_pXWayland->m_server && g_pXWayland->m_server->m_xwaylandClient == c;
#else
    return false;
#endif
}

struct SClientInput {
    std::vector<SP<CWLKeyboardResource>> kbs;
    std::vector<SP<CWLPointerResource>>  ptrs;
};

// all wl_seat resources of the client (Hyprland keeps the seat's own list private) → their keyboards and pointers
static SClientInput clientInput(wl_client* client) {
    SClientInput out;
    if (!client)
        return out;
    wl_client_for_each_resource(
        client,
        [](wl_resource* r, void* data) -> wl_iterator_result {
            if (std::string_view(wl_resource_get_class(r)) != "wl_seat")
                return WL_ITERATOR_CONTINUE;
            auto* o = (SClientInput*)data;
            if (auto s = CWLSeatResource::fromResource(r)) {
                for (auto const& k : s->m_keyboards)
                    if (auto kk = k.lock())
                        o->kbs.push_back(kk);
                for (auto const& p : s->m_pointers)
                    if (auto pp = p.lock())
                        o->ptrs.push_back(pp);
            }
            return WL_ITERATOR_CONTINUE;
        },
        &out);
    return out;
}

// is the target a different client than the user's focus (and not XWayland)? then direct delivery is possible
static bool canDirect(SP<CWLSurfaceResource> surf, SP<CWLSurfaceResource> userFocus) {
    if (!surf)
        return false;
    auto c = surf->client();
    if (!c || isXWayland(c))
        return false;
    return !userFocus || userFocus->client() != c;
}

// ---------- pointer: direct delivery, or else borrow the focus for the call and give it back to the user

struct SPointerBorrow;
inline SPointerBorrow* g_ptr = nullptr; // current "borrow": motion/button/axis go through it

struct SPointerBorrow {
    bool                                ok = false, direct = false;
    std::vector<SP<CWLPointerResource>> ptrs;
    SPointerBorrow(const STarget& t) {
        if (!t.surf)
            return;
        if (canDirect(t.surf, g_pSeatManager->m_state.pointerFocus.lock())) {
            ptrs = clientInput(t.surf->client()).ptrs;
            if (!ptrs.empty()) {
                direct = ok = true;
                for (auto& p : ptrs) {
                    p->sendEnter(t.surf, t.local);
                    p->sendFrame();
                }
                g_ptr = this;
                return;
            }
        }
        g_pSeatManager->setPointerFocus(t.surf, t.local);
        ok = g_pSeatManager->m_state.pointerFocus.lock() == t.surf;
        g_ptr = this;
    }
    ~SPointerBorrow() {
        g_ptr = nullptr;
        if (direct) {
            for (auto& p : ptrs) {
                p->sendLeave();
                p->sendFrame();
            }
            return;
        }
        // pointer focus goes back to the surface under the user's mouse (window and keyboard untouched)
        g_pInputManager->refocusPointer();
    }
};

static void frame() {
    if (g_ptr && g_ptr->direct)
        for (auto& p : g_ptr->ptrs)
            p->sendFrame();
    else
        g_pSeatManager->sendPointerFrame();
}

static void motion(uint32_t& t, const Vector2D& local) {
    if (g_ptr && g_ptr->direct)
        for (auto& p : g_ptr->ptrs)
            p->sendMotion(t, local);
    else
        g_pSeatManager->sendPointerMotion(t, local);
    frame();
}

static void button(uint32_t& t, uint32_t btn, bool down) {
    auto st = down ? WL_POINTER_BUTTON_STATE_PRESSED : WL_POINTER_BUTTON_STATE_RELEASED;
    if (g_ptr && g_ptr->direct)
        for (auto& p : g_ptr->ptrs)
            p->sendButton(t, btn, st);
    else
        g_pSeatManager->sendPointerButton(t, btn, st);
    frame();
}

static void axis1(uint32_t t, wl_pointer_axis a, double value, int s) {
    if (g_ptr && g_ptr->direct) {
        for (auto& p : g_ptr->ptrs) {
            p->sendAxis(t, a, value);
            p->sendAxisSource(WL_POINTER_AXIS_SOURCE_WHEEL);
            p->sendAxisRelativeDirection(a, WL_POINTER_AXIS_RELATIVE_DIRECTION_IDENTICAL);
            if (p->version() >= 8)
                p->sendAxisValue120(a, 120 * s);
            else
                p->sendAxisDiscrete(a, s);
        }
    } else
        g_pSeatManager->sendPointerAxis(t, a, value, s, 120 * s, WL_POINTER_AXIS_SOURCE_WHEEL, WL_POINTER_AXIS_RELATIVE_DIRECTION_IDENTICAL);
    frame();
}

static uint32_t parseButton(const std::string& s) {
    if (s == "right" || s == "3")
        return BTN_RIGHT;
    if (s == "middle" || s == "2")
        return BTN_MIDDLE;
    return BTN_LEFT;
}

// ---------- keyboard

struct SKeyboardBorrow;
inline SKeyboardBorrow* g_kb = nullptr; // current "borrow": keys and modifiers go through it

// direct: enter to the agent's window on its client → keys → leave; the seat focus (the user's window) does not change.
// If the target is the window the user has focused (@focus, dictation), just send keys through the seat.
// If it is another window of the same client, or XWayland, use the old way: borrow the seat focus and give it back.
struct SKeyboardBorrow {
    SP<CWLSurfaceResource>               prev;
    bool                                 ok = false, direct = false;
    std::vector<SP<CWLKeyboardResource>> kbs;
    SKeyboardBorrow(SP<CWLSurfaceResource> surf) {
        prev = g_pSeatManager->m_state.keyboardFocus.lock();
        if (!surf)
            return;
        g_kb = this;
        if (prev != surf && canDirect(surf, prev)) {
            kbs = clientInput(surf->client()).kbs;
            if (!kbs.empty()) {
                direct = ok = true;
                wl_array keys;
                wl_array_init(&keys);
                auto kb     = g_pSeatManager->m_keyboard.lock();
                auto locked = kb ? kb->m_modifiersState.locked : 0;
                auto group  = kb ? kb->m_modifiersState.group : 0;
                for (auto& k : kbs) {
                    k->sendEnter(surf, &keys);
                    k->sendMods(0, 0, locked, group); // the agent does not need the user's real modifiers
                }
                wl_array_release(&keys);
                return;
            }
        }
        if (prev != surf)
            g_pSeatManager->setKeyboardFocus(surf);
        ok = g_pSeatManager->m_state.keyboardFocus.lock() == surf;
    }
    void mods(uint32_t depressed, uint32_t latched, uint32_t locked, uint32_t group) {
        if (direct)
            for (auto& k : kbs)
                k->sendMods(depressed, latched, locked, group);
        else
            g_pSeatManager->sendKeyboardMods(depressed, latched, locked, group);
    }
    void key(uint32_t t, uint32_t code, wl_keyboard_key_state st) {
        if (direct)
            for (auto& k : kbs)
                k->sendKey(t, code, st);
        else
            g_pSeatManager->sendKeyboardKey(t, code, st);
    }
    ~SKeyboardBorrow() {
        g_kb = nullptr;
        if (direct) {
            auto kb = g_pSeatManager->m_keyboard.lock();
            for (auto& k : kbs) {
                k->sendMods(0, 0, kb ? kb->m_modifiersState.locked : 0, kb ? kb->m_modifiersState.group : 0);
                k->sendLeave();
            }
            return;
        }
        if (!ok && !prev)
            return;
        auto kb = g_pSeatManager->m_keyboard.lock();
        if (g_pSeatManager->m_state.keyboardFocus.lock() != prev)
            g_pSeatManager->setKeyboardFocus(prev); // on focus enter the client receives the real modifiers
        else if (kb)
            g_pSeatManager->sendKeyboardMods(kb->m_modifiersState.depressed, kb->m_modifiersState.latched, kb->m_modifiersState.locked,
                                             kb->m_modifiersState.group);
    }
};

struct SKeyHit {
    xkb_keycode_t      code  = 0;
    xkb_layout_index_t group = 0;
    xkb_mod_mask_t     mods  = 0;
};

static xkb_keymap* keymap() {
    auto kb = g_pSeatManager->m_keyboard.lock();
    return kb ? kb->m_xkbKeymap : nullptr;
}

static uint32_t modMask(xkb_keymap* km, const char* name) {
    auto i = xkb_keymap_mod_get_index(km, name);
    return i == XKB_MOD_INVALID ? 0 : (1u << i);
}

// find the key, layout and modifiers that produce a keysym; the active layout first
static bool findKeysym(xkb_keysym_t sym, SKeyHit& out) {
    auto km = keymap();
    if (!km)
        return false;
    auto               kb     = g_pSeatManager->m_keyboard.lock();
    xkb_layout_index_t active = kb ? kb->m_modifiersState.group : 0;
    auto               nl     = xkb_keymap_num_layouts(km);
    std::vector<xkb_layout_index_t> order{active};
    for (xkb_layout_index_t l = 0; l < nl; ++l)
        if (l != active)
            order.push_back(l);
    for (auto layout : order) {
        for (xkb_keycode_t kc = xkb_keymap_min_keycode(km); kc <= xkb_keymap_max_keycode(km); ++kc) {
            auto nlev = xkb_keymap_num_levels_for_key(km, kc, layout);
            for (xkb_level_index_t lev = 0; lev < nlev; ++lev) {
                const xkb_keysym_t* syms = nullptr;
                int                 n    = xkb_keymap_key_get_syms_by_level(km, kc, layout, lev, &syms);
                if (n != 1 || syms[0] != sym)
                    continue;
                xkb_mod_mask_t masks[8];
                size_t         nm = xkb_keymap_key_get_mods_for_level(km, kc, layout, lev, masks, 8);
                out.code          = kc;
                out.group         = layout;
                out.mods          = nm ? masks[0] : 0;
                return true;
            }
        }
    }
    return false;
}

// press a key (evdev code = xkb − 8) with modifiers and layout; modifiers are held only during the press
static void tap(uint32_t& t, const SKeyHit& k, xkb_mod_mask_t extraMods) {
    auto kb     = g_pSeatManager->m_keyboard.lock();
    auto locked = kb ? kb->m_modifiersState.locked : 0;
    g_kb->mods(k.mods | extraMods, 0, locked, k.group);
    g_kb->key(t++, k.code - 8, WL_KEYBOARD_KEY_STATE_PRESSED);
    g_kb->key(t++, k.code - 8, WL_KEYBOARD_KEY_STATE_RELEASED);
}

static std::vector<std::string> split(const std::string& s, char d) {
    std::vector<std::string> out;
    std::string              cur;
    std::stringstream        ss(s);
    while (std::getline(ss, cur, d))
        if (!cur.empty())
            out.push_back(cur);
    return out;
}

static std::string doKey(const std::string& combo, SP<CWLSurfaceResource> surf) {
    auto km = keymap();
    if (!km)
        return "error: no keyboard";
    xkb_mod_mask_t mods = 0;
    auto           parts = split(combo, '+');
    if (parts.empty())
        return "error: empty combination";
    for (size_t i = 0; i + 1 < parts.size(); ++i) {
        std::string m = parts[i];
        for (auto& c : m)
            c = tolower(c);
        if (m == "ctrl" || m == "control")
            mods |= modMask(km, XKB_MOD_NAME_CTRL);
        else if (m == "shift")
            mods |= modMask(km, XKB_MOD_NAME_SHIFT);
        else if (m == "alt")
            mods |= modMask(km, XKB_MOD_NAME_ALT);
        else if (m == "super" || m == "meta" || m == "win" || m == "logo")
            mods |= modMask(km, XKB_MOD_NAME_LOGO);
        else
            return "error: unknown modifier " + m;
    }
    auto sym = xkb_keysym_from_name(parts.back().c_str(), XKB_KEYSYM_NO_FLAGS);
    if (sym == XKB_KEY_NoSymbol)
        sym = xkb_keysym_from_name(parts.back().c_str(), XKB_KEYSYM_CASE_INSENSITIVE);
    if (sym == XKB_KEY_NoSymbol && parts.back().size() <= 4) {
        // a single character: "a", "/", or a Cyrillic letter
        uint32_t cp = 0;
        auto     s  = parts.back();
        unsigned char c0 = s[0];
        if (c0 < 0x80) cp = c0;
        else if ((c0 >> 5) == 6 && s.size() >= 2) cp = ((c0 & 0x1f) << 6) | (s[1] & 0x3f);
        else if ((c0 >> 4) == 14 && s.size() >= 3) cp = ((c0 & 0x0f) << 12) | ((s[1] & 0x3f) << 6) | (s[2] & 0x3f);
        sym = xkb_utf32_to_keysym(cp);
    }
    if (sym == XKB_KEY_NoSymbol)
        return "error: unknown key " + parts.back();
    SKeyHit k;
    // with modifiers (ctrl+c): the lowercase key of the Latin layout, since that is how shortcuts are interpreted
    if (!findKeysym(xkb_keysym_to_lower(sym), k) && !findKeysym(sym, k))
        return "error: key not in layout";
    if (xkb_keysym_to_lower(sym) != sym && !mods) {
        findKeysym(sym, k); // a single uppercase letter: with the Shift level
    }
    SKeyboardBorrow kb(surf);
    if (!kb.ok)
        return "error: window did not accept keyboard focus";
    uint32_t t = nowMs();
    tap(t, k, mods);
    return "ok";
}

// UTF-8 → code points
static std::vector<uint32_t> utf8(const std::string& s) {
    std::vector<uint32_t> out;
    for (size_t i = 0; i < s.size();) {
        unsigned char c = s[i];
        uint32_t      cp;
        int           n;
        if (c < 0x80) { cp = c; n = 1; }
        else if ((c >> 5) == 6) { cp = c & 0x1f; n = 2; }
        else if ((c >> 4) == 14) { cp = c & 0x0f; n = 3; }
        else { cp = c & 0x07; n = 4; }
        for (int j = 1; j < n && i + j < s.size(); ++j)
            cp = (cp << 6) | (s[i + j] & 0x3f);
        out.push_back(cp);
        i += n;
    }
    return out;
}

static std::string doType(const std::string& text, SP<CWLSurfaceResource> surf) {
    if (!keymap())
        return "error: no keyboard";
    std::vector<SKeyHit> keys;
    std::string          missing;
    for (auto cp : utf8(text)) {
        xkb_keysym_t sym = cp == '\n' ? XKB_KEY_Return : cp == '\t' ? XKB_KEY_Tab : xkb_utf32_to_keysym(cp);
        SKeyHit      k;
        if (!findKeysym(sym, k)) {
            missing += std::format("U+{:04X} ", cp);
            continue;
        }
        keys.push_back(k);
    }
    if (!missing.empty())
        return "error: not in layouts: " + missing; // nothing is typed, the caller falls back to the clipboard; core/akari/hands.py matches this text
    SKeyboardBorrow kb(surf);
    if (!kb.ok)
        return "error: window did not accept keyboard focus";
    uint32_t t = nowMs();
    for (auto& k : keys)
        tap(t, k, 0);
    return std::format("ok {}", keys.size());
}

// ---------- commands

static std::string handleCmd(const std::string& req) {
    std::stringstream ss(req);
    std::string       word, cmd;
    ss >> word; // "hand"
    ss >> cmd;
    // the hand does not work under the lock screen: the windows behind it are off limits
    if (cmd != "where" && g_pSessionLockManager && g_pSessionLockManager->isSessionLocked())
        return "error: screen is locked";
    auto num = [&](double& v) { return (bool)(ss >> v); };

    if (cmd == "where") {
        double x, y;
        if (!num(x) || !num(y))
            return "error: hand where X Y";
        auto t = findTarget({x, y});
        return std::format("{} local={:.1f},{:.1f}", t.what, t.local.x, t.local.y);
    }
    if (cmd == "click") {
        double x, y;
        if (!num(x) || !num(y))
            return "error: hand click X Y [btn] [N]";
        std::string b = "left";
        int         n = 1;
        ss >> b >> n;
        auto t = findTarget({x, y});
        if (!t.surf)
            return "error: " + t.what;
        uint32_t btn = parseButton(b);
        {
            SPointerBorrow pb(t);
            if (!pb.ok)
                return "error: surface did not accept the pointer (grab?)";
            uint32_t ms = nowMs();
            motion(ms, t.local);
            for (int i = 0; i < std::max(1, n); ++i) {
                button(ms, btn, true);
                ms += 30;
                button(ms, btn, false);
                ms += 30;
            }
        }
        g_lastKbTarget = t.kbSurf;
        g_lastWhat     = t.what;
        return "ok " + t.what;
    }
    if (cmd == "drag") {
        double x1, y1, x2, y2;
        if (!num(x1) || !num(y1) || !num(x2) || !num(y2))
            return "error: hand drag X1 Y1 X2 Y2 [btn] [steps]";
        std::string b     = "left";
        int         steps = 24;
        ss >> b >> steps;
        auto t = findTarget({x1, y1});
        if (!t.surf)
            return "error: " + t.what;
        // during a drag events go to the same surface (like the implicit grab while a button is held)
        Vector2D origin = Vector2D{x1, y1} - t.local;
        SPointerBorrow pb(t);
        if (!pb.ok)
            return "error: surface did not accept the pointer";
        uint32_t ms  = nowMs();
        uint32_t btn = parseButton(b);
        motion(ms, t.local);
        button(ms, btn, true);
        steps = std::clamp(steps, 1, 200);
        for (int i = 1; i <= steps; ++i) {
            ms += 8;
            double f = (double)i / steps;
            motion(ms, Vector2D{x1 + (x2 - x1) * f, y1 + (y2 - y1) * f} - origin);
        }
        ms += 8;
        button(ms, btn, false);
        g_lastKbTarget = t.kbSurf;
        g_lastWhat     = t.what;
        return "ok " + t.what;
    }
    if (cmd == "scroll") {
        double x, y, dx = 0, dy = 0;
        if (!num(x) || !num(y) || !num(dx) || !num(dy))
            return "error: hand scroll X Y DX DY";
        auto t = findTarget({x, y});
        if (!t.surf)
            return "error: " + t.what;
        SPointerBorrow pb(t);
        if (!pb.ok)
            return "error: surface did not accept the pointer";
        uint32_t ms = nowMs();
        motion(ms, t.local);
        auto axis = [&](wl_pointer_axis a, double notches) {
            if (notches == 0)
                return;
            int n = (int)std::round(std::abs(notches));
            int s = notches > 0 ? 1 : -1;
            for (int i = 0; i < std::max(1, n); ++i) {
                axis1(ms, a, 15.0 * s, s);
                ms += 16;
            }
        };
        axis(WL_POINTER_AXIS_VERTICAL_SCROLL, dy);
        axis(WL_POINTER_AXIS_HORIZONTAL_SCROLL, dx);
        return "ok " + t.what;
    }
    if (cmd == "key" || cmd == "type") {
        // everything after the command name, newlines included (getline would cut the text at the first line)
        std::string rest = req.substr(std::min(req.size(), req.find(cmd) + cmd.size()));
        if (!rest.empty() && rest[0] == ' ')
            rest.erase(0, 1);
        // target: @focus is the window with keyboard focus (user dictation), @X,Y the window at the point;
        // by default the window of the hand's last click, or the focused window if there is none
        SP<CWLSurfaceResource> surf = g_lastKbTarget.lock();
        if (!rest.empty() && rest[0] == '@') {
            auto        sp  = rest.find(' ');
            std::string tok = rest.substr(1, sp == std::string::npos ? std::string::npos : sp - 1);
            rest            = sp == std::string::npos ? "" : rest.substr(sp + 1);
            if (tok == "focus")
                surf = nullptr;
            else if (tok == "last")
                ; // last-click window (explicit, so text starting with "@" is not taken for an address)
            else {
                double x = 0, y = 0;
                if (sscanf(tok.c_str(), "%lf,%lf", &x, &y) != 2)
                    return "error: address must be @X,Y or @focus";
                auto t = findTarget({x, y});
                if (!t.kbSurf)
                    return "error: " + t.what;
                surf = t.kbSurf;
            }
        }
        if (!surf)
            surf = g_pSeatManager->m_state.keyboardFocus.lock();
        if (cmd == "key") {
            while (!rest.empty() && isspace((unsigned char)rest.back()))
                rest.pop_back();
            return doKey(rest, surf);
        }
        return doType(rest, surf);
    }
    if (cmd == "target") {
        return g_lastKbTarget.lock() ? g_lastWhat : "none"; // core/akari/hands.py compares against this
    }
    if (cmd == "forget") {
        g_lastKbTarget.reset();
        return "ok";
    }
    return "error: hand where|click|drag|scroll|key|type";
}

APICALL EXPORT std::string PLUGIN_API_VERSION() {
    return HYPRLAND_API_VERSION;
}

APICALL EXPORT PLUGIN_DESCRIPTION_INFO PLUGIN_INIT(HANDLE handle) {
    PHANDLE = handle;
    // built against a different Hyprland: refuse to load (mismatched struct layouts would crash the whole session)
    // compare the Hyprland, aquamarine and hyprutils commits (server 0.57.2 reports hyprgraphics wrongly; the plugin doesn't need it)
    auto core = [](std::string h) { return h.substr(0, h.find("_hg_")); };
    if (core(__hyprland_api_get_hash()) != core(__hyprland_api_get_client_hash()))
        throw std::runtime_error(std::format("akari-hand was built for a different Hyprland version ({} ≠ {}): rebuild with make", __hyprland_api_get_hash(), __hyprland_api_get_client_hash()));
    g_cmd   = HyprlandAPI::registerHyprCtlCommand(PHANDLE,
                                                  IPC::Socket1::SCommand{
                                                      .name    = "hand",
                                                      .match   = IPC::Socket1::COMMAND_MATCH_PREFIX,
                                                      .handler = [](const IPC::Socket1::SRequest& r) -> IPC::Socket1::SResponse { return handleCmd(r.command); },
                                                  });
    return {"akari-hand", "Second hand: clicks and keys without moving the user's cursor", "akari", "1.0"};
}

APICALL EXPORT void PLUGIN_EXIT() {
    if (g_cmd)
        HyprlandAPI::unregisterHyprCtlCommand(PHANDLE, g_cmd);
}
