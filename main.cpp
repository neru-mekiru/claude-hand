// akari-hand — вторая «рука» в Hyprland: клики, прокрутка и клавиши в любой точке экрана,
// а настоящий курсор пользователя стоит на месте.
//
// Как: находим поверхность под точкой (тем же хит-тестом, что и для мыши) и шлём события АДРЕСНО —
// в wl_pointer/wl_keyboard только клиента этой поверхности (enter → события → leave), а фокус сиденья
// (m_state.keyboardFocus/pointerFocus) не трогаем. Окно пользователя не получает ни leave, ни enter:
// пока рука печатает в Antigravity, пользователь печатает и кликает в своём окне (16.12).
// Старый путь «занять фокус сиденья и вернуть» остался только на случай, когда цель — тот же клиент,
// что сейчас у пользователя (второе окно того же Zen), и для окон XWayland.
//
// hyprctl hand where X Y                 — что под точкой (для отладки)
// hyprctl hand click X Y [left|right|middle] [N]   — клик (N=2 — двойной)
// hyprctl hand drag X1 Y1 X2 Y2 [btn] [шаги]
// hyprctl hand scroll X Y DX DY          — прокрутка в «щелчках» колеса (DY>0 — вниз)
// hyprctl hand key [@X,Y|@focus|@last] COMBO  — ctrl+shift+t, Return, alt+F4 … окну последнего клика (или в точке / с фокусом)
// hyprctl hand type [@X,Y|@focus|@last] ТЕКСТ — текст туда же; раскладки берутся из xkb (кириллица тоже), символа нет — ошибка
// hyprctl hand forget                    — забыть окно последнего клика (дальше клавиши — окну с фокусом)
// Координаты — логические координаты Hyprland (как у hyprctl cursorpos).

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
inline WP<CWLSurfaceResource>           g_lastKbTarget; // окно последнего клика — туда идут key/type
inline std::string                      g_lastWhat;     // его описание («window kitty — заголовок»)

struct STarget {
    SP<CWLSurfaceResource> surf;        // куда слать указатель
    SP<CWLSurfaceResource> kbSurf;      // куда слать клавиатуру (корневая поверхность окна/слоя)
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
        t.what = "нет монитора в этой точке";
        return t;
    }
    auto  ht = Desktop::viewState()->hitTest();
    PHLLS ls;
    // 1) всплывающие окна слоёв, 2) overlay и top, 3) окна, 4) bottom и background — порядок как у мыши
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
        // у окон XWayland windowSurfaceAt падает на проверке (у мыши Hyprland для них свой путь):
        // берём корневую поверхность окна, X-сервер сам разведёт событие по своим окнам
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
        t.what = std::format("рамка окна {}", w->metadata().appID());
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
    t.what = "пусто";
    return t;
}

// ---------- адресная доставка: ресурсы wl_keyboard / wl_pointer одного клиента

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

// все wl_seat клиента (сам список сиденья у Hyprland закрыт) → их клавиатуры и указатели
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

// цель — у другого клиента, чем фокус пользователя (и не XWayland)? тогда можно адресно
static bool canDirect(SP<CWLSurfaceResource> surf, SP<CWLSurfaceResource> userFocus) {
    if (!surf)
        return false;
    auto c = surf->client();
    if (!c || isXWayland(c))
        return false;
    return !userFocus || userFocus->client() != c;
}

// ---------- указатель: адресно, а если нельзя — занять фокус на время вызова и вернуть пользователю

struct SPointerBorrow;
inline SPointerBorrow* g_ptr = nullptr; // текущий «заём» — через него идут motion/button/axis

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
        // фокус указателя — снова на поверхность под мышью пользователя (окно и клавиатуру не трогает)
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

// ---------- клавиатура

struct SKeyboardBorrow;
inline SKeyboardBorrow* g_kb = nullptr; // текущий «заём» — через него идут клавиши и модификаторы

// адресно: enter окну агента у его клиента → клавиши → leave; фокус сиденья (окно пользователя) не меняется.
// Если цель — то же окно, что у пользователя в фокусе (@focus, диктовка), — просто клавиши через сиденье.
// Если другое окно того же клиента или XWayland — по-старому: занять фокус сиденья и вернуть.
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
                    k->sendMods(0, 0, locked, group); // настоящие модификаторы пользователя агенту не нужны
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
            g_pSeatManager->setKeyboardFocus(prev); // при входе фокуса клиенту приходят настоящие модификаторы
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

// найти клавишу, раскладку и модификаторы, дающие keysym; сначала — в активной раскладке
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

// нажать клавишу (код evdev = xkb − 8) c модификаторами и раскладкой; моды держим только на время нажатия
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
        return "error: нет клавиатуры";
    xkb_mod_mask_t mods = 0;
    auto           parts = split(combo, '+');
    if (parts.empty())
        return "error: пустое сочетание";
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
            return "error: неизвестный модификатор " + m;
    }
    auto sym = xkb_keysym_from_name(parts.back().c_str(), XKB_KEYSYM_NO_FLAGS);
    if (sym == XKB_KEY_NoSymbol)
        sym = xkb_keysym_from_name(parts.back().c_str(), XKB_KEYSYM_CASE_INSENSITIVE);
    if (sym == XKB_KEY_NoSymbol && parts.back().size() <= 4) {
        // один символ: «a», «ф», «/»
        uint32_t cp = 0;
        auto     s  = parts.back();
        unsigned char c0 = s[0];
        if (c0 < 0x80) cp = c0;
        else if ((c0 >> 5) == 6 && s.size() >= 2) cp = ((c0 & 0x1f) << 6) | (s[1] & 0x3f);
        else if ((c0 >> 4) == 14 && s.size() >= 3) cp = ((c0 & 0x0f) << 12) | ((s[1] & 0x3f) << 6) | (s[2] & 0x3f);
        sym = xkb_utf32_to_keysym(cp);
    }
    if (sym == XKB_KEY_NoSymbol)
        return "error: неизвестная клавиша " + parts.back();
    SKeyHit k;
    // с модификаторами (ctrl+c) — клавиша латинской раскладки по нижнему регистру: так понимают сочетания
    if (!findKeysym(xkb_keysym_to_lower(sym), k) && !findKeysym(sym, k))
        return "error: клавиши нет в раскладке";
    if (xkb_keysym_to_lower(sym) != sym && !mods) {
        findKeysym(sym, k); // одиночная заглавная — с Shift уровня
    }
    SKeyboardBorrow kb(surf);
    if (!kb.ok)
        return "error: окно не приняло фокус клавиатуры";
    uint32_t t = nowMs();
    tap(t, k, mods);
    return "ok";
}

// UTF-8 → кодовые точки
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
        return "error: нет клавиатуры";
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
        return "error: нет в раскладках: " + missing; // ничего не печатаем — пусть вызывающий возьмёт буфер обмена
    SKeyboardBorrow kb(surf);
    if (!kb.ok)
        return "error: окно не приняло фокус клавиатуры";
    uint32_t t = nowMs();
    for (auto& k : keys)
        tap(t, k, 0);
    return std::format("ok {}", keys.size());
}

// ---------- команды

static std::string handleCmd(const std::string& req) {
    std::stringstream ss(req);
    std::string       word, cmd;
    ss >> word; // "hand"
    ss >> cmd;
    // под экраном блокировки рука не работает: окна за ним — не её дело
    if (cmd != "where" && g_pSessionLockManager && g_pSessionLockManager->isSessionLocked())
        return "error: экран заблокирован";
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
                return "error: поверхность не приняла указатель (захват?)";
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
        // во время перетаскивания события идут той же поверхности (как неявный захват при зажатой кнопке)
        Vector2D origin = Vector2D{x1, y1} - t.local;
        SPointerBorrow pb(t);
        if (!pb.ok)
            return "error: поверхность не приняла указатель";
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
            return "error: поверхность не приняла указатель";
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
        // всё после имени команды, переводы строк тоже (getline обрезал бы текст на первой строке)
        std::string rest = req.substr(std::min(req.size(), req.find(cmd) + cmd.size()));
        if (!rest.empty() && rest[0] == ' ')
            rest.erase(0, 1);
        // кому: @focus — окну с фокусом клавиатуры (диктовка пользователя), @X,Y — окну в точке,
        // по умолчанию — окну последнего клика руки, а если его нет — окну с фокусом
        SP<CWLSurfaceResource> surf = g_lastKbTarget.lock();
        if (!rest.empty() && rest[0] == '@') {
            auto        sp  = rest.find(' ');
            std::string tok = rest.substr(1, sp == std::string::npos ? std::string::npos : sp - 1);
            rest            = sp == std::string::npos ? "" : rest.substr(sp + 1);
            if (tok == "focus")
                surf = nullptr;
            else if (tok == "last")
                ; // окно последнего клика (явно — чтобы текст, начинающийся с «@», не приняло за адрес)
            else {
                double x = 0, y = 0;
                if (sscanf(tok.c_str(), "%lf,%lf", &x, &y) != 2)
                    return "error: адрес вида @X,Y или @focus";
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
        return g_lastKbTarget.lock() ? g_lastWhat : "нет";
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
    // собран под другой Hyprland — не грузиться (иначе разные раскладки структур = падение всей сессии)
    // сверяем коммит Hyprland, aquamarine и hyprutils (hyprgraphics сервер 0.57.2 отчитывает неверно, плагину он не нужен)
    auto core = [](std::string h) { return h.substr(0, h.find("_hg_")); };
    if (core(__hyprland_api_get_hash()) != core(__hyprland_api_get_client_hash()))
        throw std::runtime_error(std::format("akari-hand собран под другую версию Hyprland ({} ≠ {}): пересобрать make", __hyprland_api_get_hash(), __hyprland_api_get_client_hash()));
    g_cmd   = HyprlandAPI::registerHyprCtlCommand(PHANDLE,
                                                  IPC::Socket1::SCommand{
                                                      .name    = "hand",
                                                      .match   = IPC::Socket1::COMMAND_MATCH_PREFIX,
                                                      .handler = [](const IPC::Socket1::SRequest& r) -> IPC::Socket1::SResponse { return handleCmd(r.command); },
                                                  });
    return {"akari-hand", "Вторая рука: клики и клавиши без движения курсора пользователя", "akari", "1.0"};
}

APICALL EXPORT void PLUGIN_EXIT() {
    if (g_cmd)
        HyprlandAPI::unregisterHyprCtlCommand(PHANDLE, g_cmd);
}
