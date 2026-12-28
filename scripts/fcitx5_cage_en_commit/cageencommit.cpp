#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <unistd.h>

#include <atomic>
#include <cctype>
#include <chrono>
#include <cstdlib>
#include <fstream>
#include <memory>
#include <sstream>
#include <string>
#include <thread>
#include <vector>

#include <fcitx-utils/eventdispatcher.h>
#include <fcitx-utils/key.h>
#include <fcitx-utils/keysym.h>
#include <fcitx-utils/log.h>
#include <fcitx/addonfactory.h>
#include <fcitx/addoninstance.h>
#include <fcitx/addonmanager.h>
#include <fcitx/event.h>
#include <fcitx/inputcontext.h>
#include <fcitx/inputcontextmanager.h>
#include <fcitx/inputcontextproperty.h>
#include <fcitx/inputpanel.h>
#include <fcitx/instance.h>
#include <fcitx/text.h>

namespace fcitx {
namespace {

constexpr const char *kDraftTagStart = "\xE2\x9F\xAA""EN:";
constexpr const char *kTagEnd = "\xE2\x9F\xAB";
constexpr const char *kWaitPrefix = "\xE2\x9F\xAA""WAIT\xE2\x9F\xAB";
constexpr int kTranslatorPort = 18765;

int64_t nowMs() {
    using namespace std::chrono;
    return duration_cast<milliseconds>(steady_clock::now().time_since_epoch()).count();
}

size_t prevUtf8(const std::string &s, size_t pos) {
    pos = std::min(pos, s.size());
    if (pos == 0) return 0;
    size_t i = pos - 1;
    while (i > 0 && (static_cast<unsigned char>(s[i]) & 0xC0) == 0x80) --i;
    return i;
}

size_t nextUtf8(const std::string &s, size_t pos) {
    if (pos >= s.size()) return s.size();
    size_t i = pos + 1;
    while (i < s.size() && (static_cast<unsigned char>(s[i]) & 0xC0) == 0x80) ++i;
    return i;
}

char symToAscii(KeySym sym) {
    if (sym >= FcitxKey_KP_0 && sym <= FcitxKey_KP_9) return static_cast<char>('0' + (sym - FcitxKey_KP_0));
    switch (sym) {
    case FcitxKey_KP_Decimal: return '.';
    case FcitxKey_KP_Add: return '+';
    case FcitxKey_KP_Subtract: return '-';
    case FcitxKey_KP_Multiply: return '*';
    case FcitxKey_KP_Divide: return '/';
    default: break;
    }
    uint32_t cp = Key::keySymToUnicode(sym);
    return (cp >= 0x20 && cp <= 0x7E) ? static_cast<char>(cp) : '\0';
}

// 检测文本是否包含中文汉字（纯数字/纯英文按 Enter 0ms 原样上屏，不送模型）
bool hasCjk(const std::string &s) {
    for (size_t i = 0; i + 2 < s.size(); ++i) {
        unsigned char b0 = static_cast<unsigned char>(s[i]);
        unsigned char b1 = static_cast<unsigned char>(s[i + 1]);
        unsigned char b2 = static_cast<unsigned char>(s[i + 2]);
        if ((b0 & 0xF0) == 0xE0 && (b1 & 0xC0) == 0x80 && (b2 & 0xC0) == 0x80) {
            uint32_t cp = ((b0 & 0x0F) << 12) | ((b1 & 0x3F) << 6) | (b2 & 0x3F);
            if ((cp >= 0x4E00 && cp <= 0x9FFF) || (cp >= 0x3400 && cp <= 0x4DBF)) return true;
        }
    }
    return false;
}

// 仅在手动敲大写字母开启 englishWordMode 时判断光标前是否延续英文词/版本号
bool isContinuingEnglish(const std::string &s, size_t cur) {
    if (cur == 0 || cur > s.size()) return false;
    unsigned char p = static_cast<unsigned char>(s[cur - 1]);
    if (std::isalnum(p)) return true;
    return (p == '.' || p == '_' || p == '-' || p == '/') && cur >= 2 &&
           std::isalnum(static_cast<unsigned char>(s[cur - 2]));
}

std::string jsonEscape(const std::string &s) {
    std::string out;
    out.reserve(s.size() + 16);
    for (unsigned char c : s) {
        if (c == '"') out += "\\\"";
        else if (c == '\\') out += "\\\\";
        else if (c == '\n') out += "\\n";
        else if (c == '\r') out += "\\r";
        else if (c == '\t') out += "\\t";
        else if (c >= 0x20) out.push_back(static_cast<char>(c));
    }
    return out;
}

// 本地 127.0.0.1 HTTP POST 极简客户端（供中译英与首词异步预热复用）
bool localHttpPost(const std::string &path, const std::string &body, int timeoutSec, std::string &respBody) {
    int fd = ::socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) return false;
    timeval tv{timeoutSec, 0};
    ::setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    ::setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_port = htons(kTranslatorPort);
    ::inet_pton(AF_INET, "127.0.0.1", &addr.sin_addr);
    if (::connect(fd, reinterpret_cast<sockaddr *>(&addr), sizeof(addr)) != 0) {
        ::close(fd);
        return false;
    }

    std::ostringstream req;
    req << "POST " << path << " HTTP/1.1\r\nHost: 127.0.0.1:18765\r\n"
        << "Content-Type: application/json\r\nContent-Length: " << body.size()
        << "\r\nConnection: close\r\n\r\n" << body;
    const std::string raw = req.str();
    for (size_t sent = 0; sent < raw.size();) {
        ssize_t n = ::send(fd, raw.data() + sent, raw.size() - sent, 0);
        if (n <= 0) { ::close(fd); return false; }
        sent += static_cast<size_t>(n);
    }

    std::string resp;
    char buf[4096];
    for (ssize_t n; (n = ::recv(fd, buf, sizeof(buf), 0)) > 0;) {
        resp.append(buf, static_cast<size_t>(n));
    }
    ::close(fd);

    size_t sep = resp.find("\r\n\r\n");
    if (sep == std::string::npos || resp.substr(0, sep).find(" 200 ") == std::string::npos) return false;
    respBody = resp.substr(sep + 4);
    return true;
}

bool extractJsonText(const std::string &json, std::string &out) {
    if (json.find("\"ok\": true") == std::string::npos && json.find("\"ok\":true") == std::string::npos) return false;
    size_t p = json.find("\"text\"");
    if (p == std::string::npos) return false;
    p = json.find(':', p + 6);
    if (p == std::string::npos) return false;
    p = json.find('"', p + 1);
    if (p == std::string::npos) return false;
    std::string res;
    for (++p; p < json.size(); ++p) {
        char c = json[p];
        if (c == '"') { out = std::move(res); return !out.empty(); }
        if (c == '\\' && p + 1 < json.size()) {
            char e = json[++p];
            if (e == 'n') res.push_back('\n');
            else if (e == 't') res.push_back('\t');
            else if (e == 'u' && p + 4 < json.size()) {
                unsigned int cp = std::strtoul(json.substr(p + 1, 4).c_str(), nullptr, 16);
                p += 4;
                if (cp < 0x80) res.push_back(static_cast<char>(cp));
                else if (cp < 0x800) {
                    res.push_back(static_cast<char>(0xC0 | (cp >> 6)));
                    res.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
                } else {
                    res.push_back(static_cast<char>(0xE0 | (cp >> 12)));
                    res.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F)));
                    res.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
                }
            } else res.push_back(e);
        } else {
            res.push_back(c);
        }
    }
    return false;
}

struct DraftState : public InputContextProperty {
    std::string draft;
    std::string previewOriginZh; // Tab 预览时记住原中文，最终 Enter 上屏时完整同步进伴读窗历史
    size_t cursor = 0;
    bool englishWordMode = false; // 手敲大写字母开启；选词/空格/移光标/标点自动退出
    bool codeSpanMode = false;    // 敲反引号 ` 开启代码词直输，再敲 ` 闭合恢复中文
    bool translating = false;
    uint64_t gen = 0;
    std::vector<Key> pendingKeys; // 翻译等待期间的按键缓冲，译文上屏后自动无缝回放

    void insert(const std::string &t) {
        cursor = std::min(cursor, draft.size());
        draft.insert(cursor, t);
        cursor += t.size();
    }
    void insertChar(char c) {
        cursor = std::min(cursor, draft.size());
        draft.insert(cursor, 1, c);
        ++cursor;
    }
};

bool isPanelActive(const InputPanel &panel) {
    if (!panel.preedit().empty() || !panel.clientPreedit().empty()) return true;
    if (panel.candidateList() && !panel.candidateList()->empty()) return true;
    // 兼容 fcitx5-pinyin 的 v / ; 快速英文模式（QuickPhrase 使用 auxUp 显示当前串，不以 ⟪ 开头）
    if (!panel.auxUp().empty()) {
        const std::string aux = panel.auxUp().toString();
        if (aux.rfind("\xE2\x9F\xAA", 0) != 0) return true;
    }
    return false;
}

class CageEnCommitModule final : public AddonInstance {
public:
    explicit CageEnCommitModule(Instance *instance)
        : instance_(instance),
          prefsPath_(std::string(std::getenv("HOME") ? std::getenv("HOME") : "/home/claude") +
                     "/.config/claude-cage/translate_prefs.json"),
          factory_([](InputContext &) { return new DraftState(); }) {
        dispatcher_.attach(&instance_->eventLoop());
        instance_->inputContextManager().registerProperty("cageEnCommitState", &factory_);
        reloadPrefs();

        // 1. 拦截选词攒入草稿光标处，并自动恢复中文拼音态（选完 2 pro 立即可接着打中文）
        commitConn_ = instance_->connect<Instance::CommitFilter>([this](InputContext *ic, std::string &orig) {
            if (!ic || orig.empty() || bypassCommit_) return;
            reloadPrefs();
            if (!enabled_ || instance_->inputMethod(ic) != "pinyin") return;
            auto *st = ic->propertyFor(&factory_);
            if (!st) return;
            const bool wasEmpty = st->draft.empty();
            if (st->translating) { st->translating = false; st->pendingKeys.clear(); ++st->gen; }
            st->insert(orig);
            st->englishWordMode = false;
            st->codeSpanMode = false;
            orig.clear();
            if (wasEmpty) maybeWarmupAsync();
            refreshPanel(ic, st);
        });

        // 2. PreInputMethod：空草稿数字/大写起手 + 编辑导航 + 混输 + Enter 译美式(纯ASCII原样直出) / Shift+Enter 发中文
        handlers_.emplace_back(instance_->watchEvent(
            EventType::InputContextKeyEvent, EventWatcherPhase::PreInputMethod, [this](Event &ev) {
                auto &ke = static_cast<KeyEvent &>(ev);
                if (ke.isRelease()) return;
                auto *ic = ke.inputContext();
                auto *st = ic ? ic->propertyFor(&factory_) : nullptr;
                if (!st) return;

                const auto key = ke.key();
                const auto sym = key.sym();
                const bool hasMod = key.states().testAny(KeyStates{KeyState::Ctrl, KeyState::Alt, KeyState::Super});
                const bool shift = key.states().test(KeyState::Shift);

                if (st->draft.empty() && !st->translating) {
                    reloadPrefs();
                    if (!enabled_ || hasMod || instance_->inputMethod(ic) != "pinyin") return;
                    const auto &panel = ic->inputPanel();
                    if (isPanelActive(panel)) return;
                    const char ch = symToAscii(sym);
                    if (ch == '`') {
                        ke.filterAndAccept();
                        st->insertChar('`');
                        st->codeSpanMode = true;
                        st->englishWordMode = false;
                        maybeWarmupAsync();
                        return refreshPanel(ic, st);
                    }
                    if (!shift && ch >= '0' && ch <= '9') {
                        ke.filterAndAccept();
                        st->insertChar(ch);
                        st->englishWordMode = false;
                        maybeWarmupAsync();
                        return refreshPanel(ic, st);
                    }
                    if (ch >= 'A' && ch <= 'Z') {
                        ke.filterAndAccept();
                        st->insertChar(ch);
                        st->englishWordMode = true;
                        maybeWarmupAsync();
                        return refreshPanel(ic, st);
                    }
                    return;
                }
                if (instance_->inputMethod(ic) != "pinyin") { clearDraft(ic, st); return; }

                if (st->translating) {
                    if (!hasMod) {
                        if (sym == FcitxKey_Escape) {
                            st->translating = false;
                            st->pendingKeys.clear();
                            ++st->gen;
                            refreshPanel(ic, st);
                        } else if (st->pendingKeys.size() < 48) {
                            st->pendingKeys.push_back(key);
                        }
                        ke.filterAndAccept();
                    }
                    return;
                }
                const auto &panel = ic->inputPanel();
                if (hasMod || isPanelActive(panel)) return;

                if (!shift && (sym == FcitxKey_Left || sym == FcitxKey_Right || sym == FcitxKey_Home || sym == FcitxKey_End)) {
                    ke.filterAndAccept();
                    if (sym == FcitxKey_Left) st->cursor = prevUtf8(st->draft, st->cursor);
                    else if (sym == FcitxKey_Right) st->cursor = nextUtf8(st->draft, st->cursor);
                    else st->cursor = (sym == FcitxKey_Home) ? 0 : st->draft.size();
                    st->englishWordMode = false;
                    st->codeSpanMode = false;
                    return refreshPanel(ic, st);
                }
                if (!shift && (sym == FcitxKey_BackSpace || sym == FcitxKey_Delete)) {
                    ke.filterAndAccept();
                    if (sym == FcitxKey_BackSpace && st->cursor > 0) {
                        size_t p = prevUtf8(st->draft, st->cursor);
                        if (st->draft[p] == '`') st->codeSpanMode = !st->codeSpanMode;
                        st->draft.erase(p, st->cursor - p);
                        st->cursor = p;
                    } else if (sym == FcitxKey_Delete && st->cursor < st->draft.size()) {
                        if (st->draft[st->cursor] == '`') st->codeSpanMode = !st->codeSpanMode;
                        st->draft.erase(st->cursor, nextUtf8(st->draft, st->cursor) - st->cursor);
                    }
                    if (!isContinuingEnglish(st->draft, st->cursor)) st->englishWordMode = false;
                    if (st->draft.empty()) st->codeSpanMode = false;
                    return refreshPanel(ic, st);
                }
                if (sym == FcitxKey_Tab && !shift) {
                    ke.filterAndAccept();
                    if (hasCjk(st->draft)) {
                        triggerTranslate(ic, st, false);
                    }
                    return;
                }
                if (sym == FcitxKey_Return || sym == FcitxKey_KP_Enter) {
                    ke.filterAndAccept();
                    if (shift || !hasCjk(st->draft)) {
                        std::string raw = st->draft;
                        std::string originZh = st->previewOriginZh;
                        clearDraft(ic, st);
                        commitBypass(ic, raw);
                        if (!shift && !originZh.empty() && !raw.empty()) {
                            recordPreviewHistoryAsync(originZh, raw);
                        }
                    } else {
                        triggerTranslate(ic, st, true);
                    }
                    return;
                }
                if (sym == FcitxKey_Escape) { ke.filterAndAccept(); return clearDraft(ic, st); }
                if (sym == FcitxKey_space && !shift) {
                    ke.filterAndAccept();
                    st->insertChar(' ');
                    st->englishWordMode = false;
                    return refreshPanel(ic, st);
                }

                const char ch = symToAscii(sym);
                if (ch == '`') {
                    ke.filterAndAccept();
                    st->insertChar('`');
                    st->codeSpanMode = !st->codeSpanMode;
                    st->englishWordMode = false;
                    return refreshPanel(ic, st);
                }
                if (st->codeSpanMode && ch >= 0x20 && ch <= 0x7E) {
                    ke.filterAndAccept();
                    st->insertChar(ch);
                    return refreshPanel(ic, st);
                }
                if (ch >= '0' && ch <= '9') {
                    ke.filterAndAccept(); st->insertChar(ch); return refreshPanel(ic, st);
                }
                if (ch >= 'A' && ch <= 'Z') {
                    ke.filterAndAccept(); st->insertChar(ch); st->englishWordMode = true; return refreshPanel(ic, st);
                }
                if (st->englishWordMode && isContinuingEnglish(st->draft, st->cursor) &&
                    ((ch >= 'a' && ch <= 'z') || ch == '.' || ch == '_' || ch == '-' || ch == '/')) {
                    ke.filterAndAccept(); st->insertChar(ch); return refreshPanel(ic, st);
                }
            }));

        // 3. PostInputMethod：兜底半角符号进入草稿，绝不漏进底层输入框
        handlers_.emplace_back(instance_->watchEvent(
            EventType::InputContextKeyEvent, EventWatcherPhase::PostInputMethod, [this](Event &ev) {
                auto &ke = static_cast<KeyEvent &>(ev);
                if (ke.isRelease() || ke.filtered()) return;
                auto *ic = ke.inputContext();
                auto *st = ic ? ic->propertyFor(&factory_) : nullptr;
                if (!st || st->draft.empty() || st->translating || instance_->inputMethod(ic) != "pinyin") return;
                const auto &panel = ic->inputPanel();
                if (isPanelActive(panel)) return;
                if (ke.key().states().testAny(KeyStates{KeyState::Ctrl, KeyState::Alt, KeyState::Super})) return;
                if (const char ch = symToAscii(ke.key().sym()); ch != '\0') {
                    ke.filterAndAccept(); st->insertChar(ch); st->englishWordMode = false; refreshPanel(ic, st);
                }
            }));

        // 4. 防止 pinyin reset() 擦掉草稿栏（若正在用 v / ; 快速英文模式则不覆盖其提示）
        auto keepAux = [this](Event &ev) {
            auto *ic = static_cast<InputContextEvent &>(ev).inputContext();
            if (!ic || instance_->inputMethod(ic) != "pinyin") return;
            if ((ev.type() == EventType::InputContextUpdateUI && static_cast<InputContextUpdateUIEvent &>(ev).component() != UserInterfaceComponent::InputPanel) ||
                (ev.type() == EventType::InputContextFlushUI && static_cast<InputContextFlushUIEvent &>(ev).component() != UserInterfaceComponent::InputPanel)) return;
            if (auto *st = ic->propertyFor(&factory_); st && (st->translating || !st->draft.empty())) {
                const auto &curAux = ic->inputPanel().auxUp();
                if (!curAux.empty() && curAux.toString().rfind("\xE2\x9F\xAA", 0) != 0) return;
                ic->inputPanel().setAuxUp(Text(auxString(st)));
            }
        };
        handlers_.emplace_back(instance_->watchEvent(EventType::InputContextUpdateUI, EventWatcherPhase::PreInputMethod, keepAux));
        handlers_.emplace_back(instance_->watchEvent(EventType::InputContextFlushUI, EventWatcherPhase::PreInputMethod, keepAux));

        // 5. 切回英文键盘时清空残留草稿
        handlers_.emplace_back(instance_->watchEvent(
            EventType::InputContextSwitchInputMethod, EventWatcherPhase::PostInputMethod, [this](Event &ev) {
                auto *ic = static_cast<InputContextEvent &>(ev).inputContext();
                if (!ic || instance_->inputMethod(ic) == "pinyin") return;
                if (auto *st = ic->propertyFor(&factory_); st && (!st->draft.empty() || st->translating)) clearDraft(ic, st);
            }));

        FCITX_INFO() << "Claude Cage EN Commit addon v4 loaded (warmup+clean). enabled=" << enabled_;
    }

    ~CageEnCommitModule() override { dispatcher_.detach(); }

private:
    static std::string auxString(DraftState *st) {
        st->cursor = std::min(st->cursor, st->draft.size());
        return st->translating ? (std::string(kWaitPrefix) + st->draft)
                               : (std::string(kDraftTagStart) + std::to_string(st->cursor) + kTagEnd + st->draft);
    }

    void maybeWarmupAsync() {
        int64_t now = nowMs();
        int64_t prev = lastWarmupMs_.load();
        if (now - prev < 120000 || !lastWarmupMs_.compare_exchange_strong(prev, now)) return;
        std::thread([]() {
            std::string dummy;
            localHttpPost("/warmup?async=1", "{}", 1, dummy);
        }).detach();
    }

    void reloadPrefs() {
        struct stat st{};
        if (::stat(prefsPath_.c_str(), &st) != 0 || st.st_mtime == lastMtime_) return;
        lastMtime_ = st.st_mtime;
        std::ifstream in(prefsPath_);
        std::ostringstream ss;
        ss << in.rdbuf();
        const std::string txt = ss.str();
        size_t pos = txt.find("\"en_commit_enabled\"");
        if (pos != std::string::npos) {
            size_t col = txt.find(':', pos);
            size_t tp = txt.find("true", col), fp = txt.find("false", col);
            if (fp != std::string::npos && (tp == std::string::npos || fp < tp)) enabled_ = false;
            else if (tp != std::string::npos) enabled_ = true;
        }
    }

    void refreshPanel(InputContext *ic, DraftState *st) {
        ic->inputPanel().setAuxUp((st->translating || !st->draft.empty()) ? Text(auxString(st)) : Text());
        ic->updateUserInterface(UserInterfaceComponent::InputPanel, true);
    }

    void clearDraft(InputContext *ic, DraftState *st) {
        st->draft.clear();
        st->previewOriginZh.clear();
        st->cursor = 0;
        st->englishWordMode = false;
        st->codeSpanMode = false;
        st->translating = false;
        st->pendingKeys.clear();
        ++st->gen;
        refreshPanel(ic, st);
    }

    void commitBypass(InputContext *ic, const std::string &text) {
        if (!ic || text.empty()) return;
        bypassCommit_ = true;
        ic->commitString(text);
        bypassCommit_ = false;
    }

    void recordPreviewHistoryAsync(const std::string &zh, const std::string &en) {
        std::thread([zh, en]() {
            std::string dummy;
            const std::string body = "{\"role\":\"user\",\"zh\":\"" + jsonEscape(zh) +
                                     "\",\"en\":\"" + jsonEscape(en) + "\",\"source\":\"ime\"}";
            localHttpPost("/history/append", body, 3, dummy);
        }).detach();
    }

    void triggerTranslate(InputContext *ic, DraftState *st, bool commitDirectly = true) {
        st->translating = true;
        st->pendingKeys.clear();
        const uint64_t gen = ++st->gen;
        const std::string src = st->draft;
        refreshPanel(ic, st);

        auto icRef = ic->watch();
        std::thread([this, icRef, gen, src, commitDirectly]() {
            std::string resp, translated;
            const std::string body = std::string("{\"text\":\"") + jsonEscape(src) +
                                     "\",\"direction\":\"zh2en\",\"stream\":false,\"record_history\":" +
                                     (commitDirectly ? "true" : "false") + "}";
            const bool ok = localHttpPost("/translate", body, 25, resp) && extractJsonText(resp, translated);
            const std::string out = ok ? translated : src;
            dispatcher_.schedule([this, icRef, gen, src, out, commitDirectly]() {
                auto *target = icRef.get();
                auto *cur = target ? target->propertyFor(&factory_) : nullptr;
                if (!cur || cur->gen != gen || !cur->translating) return;
                std::vector<Key> replay = std::move(cur->pendingKeys);
                if (commitDirectly) {
                    clearDraft(target, cur);
                    commitBypass(target, out);
                    for (const auto &k : replay) {
                        KeyEvent rev(target, k, false);
                        target->keyEvent(rev);
                    }
                } else {
                    cur->translating = false;
                    cur->draft = out;
                    cur->previewOriginZh = src;
                    cur->cursor = cur->draft.size();
                    cur->englishWordMode = true;
                    cur->codeSpanMode = false;
                    refreshPanel(target, cur);
                }
            });
        }).detach();
    }

    Instance *instance_;
    EventDispatcher dispatcher_;
    std::string prefsPath_;
    time_t lastMtime_ = 0;
    bool enabled_ = true;
    bool bypassCommit_ = false;
    std::atomic<int64_t> lastWarmupMs_{0};
    FactoryFor<DraftState> factory_;
    ScopedConnection commitConn_;
    std::vector<std::unique_ptr<HandlerTableEntry<EventHandler>>> handlers_;
};

class CageEnCommitFactory final : public AddonFactory {
public:
    AddonInstance *create(AddonManager *m) override { return new CageEnCommitModule(m->instance()); }
};

} // namespace
} // namespace fcitx

FCITX_ADDON_FACTORY(fcitx::CageEnCommitFactory)
