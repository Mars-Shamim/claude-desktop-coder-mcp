# Claude Desktop Coder MCP (CodebaseMCP)

আপনার পিসিতে চলা একটা ফ্রি, ওপেন-সোর্স লোকাল **MCP সার্ভার ও ডেস্কটপ Web IDE**। Claude Desktop (ফ্রি টায়ার / Sonnet মডেল), Claude Code, Codex, Gemini CLI, Cursor, ChatGPT (রিমোট কানেক্টরের মাধ্যমে) সহ যেকোনো MCP-সাপোর্টেড AI এতে কানেক্ট করে পেইড সাবস্ক্রিপশন ছাড়াই ঠিক Claude Code-এর মতো কাজ করতে পারে:

- **পুরো কোডবেস ইনডেক্স** থেকে সার্চ করতে পারে (কনটেক্সটে সব ঢুকাতে হয় না),
- **Claude Code / Codex-এর মতো** ফাইল পড়া, লেখা, এডিট, patch, shell কমান্ড, ব্যাকগ্রাউন্ড প্রসেস চালাতে পারে,
- **স্থায়ী মেমোরি (notes)** রাখতে পারে — আর্কিটেকচার, সিদ্ধান্ত ও কারণ, কনভেনশন, সেশন হ্যান্ডঅফ। এই নোট সব AI টুলের মধ্যে শেয়ার হয়।
- **প্রজেক্টের প্ল্যান, টু-ডু লিস্ট ও কাজের অগ্রগতি (checkpoint)** সেভ রাখে, যাতে একটা AI থেমে গেলে (যেমন ৫ ঘণ্টার লিমিট শেষ) অন্য AI ঠিক সেই জায়গা থেকে ধরতে পারে।
- **কোড-এডিটরের মতো UI** আছে: একপাশে ফাইল ট্রি, মাঝে কোড এডিটর, অন্যপাশে Handoff / Plan / Tasks / Timeline / Notes।

শুধু Python 3.9+ লাগে। `pip install` লাগে না (শুধু standard library)। UI চালাতে যেকোনো আধুনিক ব্রাউজার (Chrome/Edge/Firefox) হলেই হয়।

**ফাইল:** `codebase_mcp.py` (সার্ভার), `app_launcher.py` (ডেস্কটপ অ্যাপ লঞ্চার), `cbmcp_terminal.py` (টার্মিনাল সেশন), `cbmcp_hardware.py` (সিরিয়াল ও হার্ডওয়্যার), `codebase_ui.html` (UI, সার্ভারের পাশেই থাকতে হবে), `selftest.py` (টেস্ট), `build.py` / `codebase_mcp.spec` / `setup.iss` / `install.ps1` (পিসি অ্যাপ বিল্ড ও ইন্সটলার), `README.md`।

## ডেস্কটপ অ্যাপ হিসেবে ইন্সটল ও শেয়ার করা

1. **Windows ইন্সটলার (এক ক্লিকে ইন্সটল):**
   - গিটহাব Releases থেকে `CodebaseMCP-Setup-1.0.0.exe` ডাউনলোড করে চালান, অথবা রিপো ক্লোন করে `install.bat` (বা `powershell -ExecutionPolicy Bypass -File install.ps1`) চালান।
   - এটি `%LOCALAPPDATA%\Programs\CodebaseMCP`-এ `CodebaseMCP.exe` ও `codebase-mcp.exe` ইন্সটল করে, Start Menu ও Desktop শর্টকাট তৈরি করে, User `PATH`-এ যোগ করে এবং চাইলে Claude Desktop-এও রেজিস্টার করে।
2. **নিজে বিল্ড করতে চাইলে:**
   ```bash
   pip install pyinstaller
   python build.py --zip          # dist/CodebaseMCP/ এবং পোর্টেবল zip তৈরি করে
   iscc setup.iss                 # (ঐচ্ছিক, Inno Setup 6 থাকলে) Output/CodebaseMCP-Setup-1.0.0.exe তৈরি করে
   ```

## কীভাবে কাজ করে

```
 Claude / Codex / Gemini / ChatGPT ...
            │  MCP (stdio অথবা HTTP)
            ▼
     codebase_mcp.py ──► ~/.codebase_mcp/index.db   (SQLite: full-text index + symbol table + notes)
            │
            └──► আপনার ফাইল ও shell (backup + undo সহ)
```

AI কোডবেস "মুখস্থ" রাখে না। প্রতিবার দরকারমতো `get_context` / `search_code` / `find_symbol` দিয়ে **ঠিক যে অংশটা লাগে** সেটা টেনে আনে। আর যা শিখল (আর্কিটেকচার, সিদ্ধান্ত) সেটা `note_save` দিয়ে সেভ করে, তাই পরের চ্যাটে বা অন্য AI-তে আবার শুরু থেকে বোঝাতে হয় না। ইনডেক্স ব্যাকগ্রাউন্ডে নিজে আপডেট হয়, আর AI নিজে ফাইল বদলালে সাথে সাথে আপডেট হয়।

## চালানো

```bash
# প্রজেক্ট রেজিস্টার করে stdio মোডে চালানো (Claude Desktop/Code, Codex, Gemini CLI এই মোড চায়)
python codebase_mcp.py --project /path/to/myapp

# একাধিক প্রজেক্ট
python codebase_mcp.py --project app=/path/to/app --project api=/path/to/api

# HTTP মোড (127.0.0.1:8765) — টোকেন প্রথমবার নিজে তৈরি হয়
python codebase_mcp.py --transport http --project /path/to/myapp
python codebase_mcp.py --print-token       # টোকেন দেখা
python codebase_mcp.py --rotate-token      # নতুন টোকেন
```

Windows-এ `python` না চললে `py` ব্যবহার করুন। প্রজেক্ট না দিয়ে শুরু করলেও চলবে, তখন AI-কে বললেই `project_add` করবে।

### ক্লায়েন্টে কানেক্ট করা

নিচের কনফিগগুলো আমি লিখেছি আমার জানা ফরম্যাট অনুযায়ী। ভার্সনভেদে ফাইলের নাম বা কী বদলাতে পারে, না মিললে ওই টুলের MCP ডকুমেন্টেশন দেখুন। `PATH` জায়গায় নিজের পাথ বসান।

**Claude Desktop (এক ক্লিকে অটো-সেটআপ):**
```bash
python codebase_mcp.py --install-claude
```
এটি Windows-এর স্ট্যান্ডার্ড (`%APPDATA%\Claude`) ও Microsoft Store MSIX (`%LOCALAPPDATA%\Packages\Claude_*\LocalCache\Roaming\Claude`)—দুটো লোকেশনের মধ্যে সঠিক `claude_desktop_config.json` নিজে খুঁজে `codebase` সার্ভার যোগ করে দেয় (কনফিগ সেভ করার পর Claude Desktop রিস্টার্ট করুন)। অথবা ম্যানুয়ালি `claude_desktop_config.json`:
```json
{
  "mcpServers": {
    "codebase": {
      "command": "python",
      "args": ["C:\\tools\\codebase-mcp\\codebase_mcp.py", "--ui-port", "8765"]
    }
  }
}
```

**Claude Code:**
```bash
claude mcp add codebase -- python /path/to/codebase_mcp.py --project /path/to/myapp
```

**Codex CLI** — `~/.codex/config.toml`:
```toml
[mcp_servers.codebase]
command = "python"
args = ["/path/to/codebase_mcp.py", "--project", "/path/to/myapp"]
```

**Gemini CLI** — `~/.gemini/settings.json`:
```json
{ "mcpServers": { "codebase": { "command": "python", "args": ["/path/to/codebase_mcp.py", "--project", "/path/to/myapp"] } } }
```
HTTP দিয়ে চাইলে: `"httpUrl": "http://127.0.0.1:8765/mcp", "headers": {"Authorization": "Bearer <TOKEN>"}`।

**ChatGPT, Gemini ও অন্যান্য ওয়েব অ্যাপ:** এগুলো আপনার পিসির প্রসেস সরাসরি চালাতে পারে না, **পাবলিক HTTPS MCP URL** চায়। সেক্ষেত্রে HTTP মোডে চালিয়ে একটা টানেল দিন:
```bash
python codebase_mcp.py --transport http --project /path/to/myapp
cloudflared tunnel --url http://127.0.0.1:8765        # অথবা: ngrok http 8765
```
তারপর অ্যাপে URL দিন: `https://<tunnel-domain>/mcp?token=<TOKEN>` (হেডার সেট করা না গেলে `?token=` ব্যবহার করুন)। কানেক্টর যোগ করার মেনু ও শর্ত (যেমন Developer mode) প্ল্যান ও ভার্সনভেদে আলাদা। **সতর্কতা:** টানেল চালু থাকলে আপনার পিসির shell ইন্টারনেট থেকে টোকেন দিয়ে খোলা। কাজ শেষে বন্ধ করুন, আর ওইসময় `--read-only` বা `--no-shell` ব্যবহার করুন।

## AI-কে প্রথমে কী বলবেন

> `D:\code\myapp` প্রজেক্টটা codebase MCP-তে যোগ করো। তারপর `get_context` দিয়ে শুরু করে [কাজটা] করো। কোড বদলানোর পর টেস্ট চালাও, আর যা গুরুত্বপূর্ণ শিখলে `note_save` করে রাখো।

সার্ভার নিজেই AI-কে এই workflow নির্দেশনা (`instructions`) পাঠায়, তাই বেশিরভাগ ক্লায়েন্টে আলাদা প্রম্পট ছাড়াই ঠিকভাবে চলে।

## অ্যাপ (কোড-এডিটর UI) চালানো

```bash
# সবচেয়ে সহজ: UI সার্ভার চালু করে অ্যাপ-উইন্ডো খোলা (Chrome/Edge থাকলে --app মোডে, না থাকলে ডিফল্ট ব্রাউজারে)
python codebase_mcp.py --transport http --project /path/to/myapp --open

# অথবা Claude Desktop/Codex/Gemini CLI-র stdio সার্ভারই UI-ও দিক (একই কমান্ডে)
python codebase_mcp.py --project /path/to/myapp --ui-port 8765 --open
```

- UI-র ঠিকানা: `http://127.0.0.1:8765/?token=<TOKEN>`। প্রথমবার খুললে টোকেন ব্রাউজারে সেভ হয়ে যায় (URL থেকে সরে যায়)। টোকেন দেখতে: `python codebase_mcp.py --print-token`।
- **ফাইল ট্রি + এডিটর:** ট্রি থেকে ফাইল খুলুন, সিনট্যাক্স হাইলাইট সহ এডিট করুন, `Ctrl+S` দিয়ে সেভ। `Ctrl+K` দিয়ে পুরো কোডবেসে সার্চ। সব সেভ ব্যাকআপ হয়, `undo` দিয়ে ফেরানো যায়।
- **লাইভ আপডেট:** AI কোনো ফাইল বদলালে আপনার খোলা ফাইল নিজে আপডেট হয়। আপনি অসেভড এডিট করে থাকলে ব্যানার দেখায়, আর সেভের সময় ডিস্কে ফাইল বদলে গেছে বুঝলে ওভাররাইট করার আগে জিজ্ঞেস করে।
- ডান প্যানেল: **Handoff** (পরের AI-কে দেওয়ার ব্রিফিং, এক ক্লিকে কপি), **Plan** (এডিট ও আগের ভার্সন সহ), **Tasks** (আপনিও বদলাতে পারেন, AI দেখবে), **Timeline** (checkpoint ও ফাইল/কমান্ড অ্যাক্টিভিটি), **Notes**।
- এটা Electron/Tauri অ্যাপ নয়, লোকাল ওয়েব অ্যাপ। `--open` Chrome/Edge-কে `--app` মোডে খুলে প্রায় আলাদা অ্যাপের মতো উইন্ডো দেয়। UI-র লেবেলগুলো ইংরেজিতে।

## এক AI থেমে গেলে অন্য AI-কে কীভাবে দেবেন (Handoff)

**মূল কথা:** সার্ভার শুধু সেটাই ধরে রাখতে পারে যা AI সার্ভারের টুলের মধ্যে **লিখে রাখে**। Claude অ্যাপের ভেতরের "thinking" আর তার নিজস্ব টু-ডু লিস্ট সার্ভার দেখতে পায় না। তাই ব্যবস্থাটা তিন স্তরে কাজ করে:

1. **AI নিজে সেভ করে (সবচেয়ে ভালো):** সার্ভার প্রতিটি কানেক্টেড AI-কে একটা নিয়ম পাঠায়: কাজ শুরুর আগে `plan_set` ও `task_upsert`, প্রতিটি ধাপের পরে এবং **লম্বা চিন্তার আগে** `checkpoint` (সাথে `thinking`, `next_steps`, `decisions`, `blockers`)। এই নিয়মগুলো আপনার AI-র custom instructions / `CLAUDE.md` / `AGENTS.md`-তেও বসিয়ে দিন (Handoff ট্যাবে "Rules" অংশে কপি বাটন আছে), তাহলে নির্ভরযোগ্যতা বাড়ে। তবে মডেল নিয়ম ভুলে গেলে চেকপয়েন্ট বাদ পড়তে পারে, এটা সার্ভার জোর করে করাতে পারে না।
2. **অটোমেটিক লগ (AI কিছু না করলেও):** AI সার্ভারের মাধ্যমে যে ফাইল লিখেছে বা কমান্ড চালিয়েছে, সব Timeline-এ আপনাআপনি জমা হয়। Handoff-এ "শেষ checkpoint-এর পরে কী কী হয়েছে" এবং `git status/diff` আলাদা করে দেখায়। তাই মাঝপথে থেমে গেলেও কোথায় থেমেছিল বোঝা যায়।
3. **হাতে পেস্ট (যদি AI কিছুই সেভ না করে):** আগের AI-র চ্যাট থেকে টু-ডু লিস্ট বা শেষ মেসেজ কপি করে Timeline-এর "Note for the next agent" বক্সে পেস্ট করে সেভ করুন। সেটা Handoff-এর অংশ হয়ে যাবে।

**পরের AI-কে দেওয়া:**
- MCP-কানেক্টেড হলে: কিছু করতে হয় না। `get_context` সবসময় "Resume state" (প্ল্যান, খোলা টাস্ক, শেষ checkpoint) সবার আগে দেখায়, পুরোটা চাইলে `handoff_get`।
- কানেক্টেড না এমন টুলে (ওয়েব চ্যাট ইত্যাদি): Handoff ট্যাবে **Copy as ready-to-paste prompt**। সাইজ বাছা যায় (প্রায় ১.৫k থেকে ১৫k টোকেন)।

এটা আগের AI-র ভেতরের পুরো যুক্তি অক্ষরে অক্ষরে ফিরিয়ে আনে না। আনে প্ল্যান, সিদ্ধান্ত ও কারণ, অর্ধেক কাজের অবস্থা আর পরের ধাপ। এতে নতুন AI-কে আবার কোডবেস ঘেঁটে শুরু করতে হয় না, আর সেটাই টোকেন বাঁচায়।

## টুল তালিকা (৫৮টি)

| গ্রুপ | টুল |
|---|---|
| প্রজেক্ট | `project_add`, `project_list`, `project_remove`, `project_reindex`, `project_overview`, **`get_context`** |
| সার্চ | **`search_code`** (BM25 র‍্যাংকড, camelCase/snake_case ভেঙে), `grep` (regex), `find_symbol`, `find_references`, `file_outline` |
| ফাইল পড়া | `read_file` (লাইন রেঞ্জ), `read_files`, `list_dir`, `glob` |
| ফাইল বদলানো | `write_file`, `edit_file`, `replace_lines`, `apply_patch`, `move_path`, `delete_path`, `make_dir` |
| সেফটি | `edit_history`, `undo` — সব পরিবর্তন ব্যাকআপ হয়, delete-ও ফেরত আনা যায় |
| ডায়াগনস্টিকস, Git ও Web | `get_diagnostics`, `git_status`, `git_diff`, `git_log`, `git_commit`, `web_fetch` |
| shell | `run_command`, `bg_start`, `bg_output`, `bg_stop`, `bg_list`, `system_info` |
| টার্মিনাল | `term_open`, `term_send`, `term_read`, `term_list`, `term_close` (UI টার্মিনাল ডকের সাথে শেয়ার্ড ConPTY / PTY / pipe সেশন) |
| হার্ডওয়্যার ও সিরিয়াল | `hardware_info`, `serial_open`, `serial_read`, `serial_write`, `serial_reset`, `serial_list`, `serial_close` |
| মেমোরি | `note_save`, `note_search`, `note_delete` (pinned নোট প্রতিটি `get_context`-এ আসে; নোট বদলালে পুরোনো ভার্সন রাখা হয়) |
| প্ল্যান ও অগ্রগতি | `plan_set`, `plan_get`, `task_upsert`, `task_list`, `task_delete`, **`checkpoint`**, **`handoff_get`** |

`edit_file` BOM, CRLF আর পুরোনো এনকোডিং অক্ষত রাখে। ম্যাচ না মিললে কেন মেলেনি (যেমন ইন্ডেন্টেশন) তার হিন্ট দেয়।

## নিরাপত্তা — সৎভাবে

- ডিফল্টে ফাইল টুলগুলো **শুধু রেজিস্টার করা প্রজেক্ট ফোল্ডারে** কাজ করে। পুরো পিসির জন্য `--unrestricted` দিন।
- **shell sandboxed নয়।** `run_command` আপনার ইউজারের সব অনুমতি নিয়ে চলে, তাই ফাইল-পাথ লিমিট শুধু ফাইল টুলের গার্ডরেইল, shell-এর নয়। ঝুঁকি কমাতে `--no-shell` বা `--read-only` ব্যবহার করুন। ক্লায়েন্টের per-tool অনুমোদন (approval) চালু রাখাও ভালো।
- HTTP-তে টোকেন ছাড়া কিছু চলে না, আর ডিফল্ট বাইন্ড `127.0.0.1`। `--host 0.0.0.0` দিলে LAN-এ খুলবে, দেওয়ার আগে ভাবুন।
- `.env` বা সিক্রেট ফাইলও ইনডেক্সে ঢুকতে পারে (`.gitignore`-এ থাকলে ঢোকে না)। সিক্রেট `.gitignore`-এ রাখুন।

## সীমাবদ্ধতা

- সার্চ কীওয়ার্ড/BM25 ভিত্তিক, **semantic (embedding) সার্চ নেই**। "কোথায় লগইন হ্যান্ডেল হয়" টাইপ প্রশ্নে সঠিক শব্দ দিয়ে খুঁজতে হয় (AI সাধারণত একাধিকবার খুঁজে নেয়)।
- Symbol আউটলাইন Python-এ নিখুঁত (AST), বাকি ভাষায় (JS/TS, C/C++/`.ino`, Java, Go, Rust ইত্যাদি) regex ভিত্তিক, ফাংশনের শেষ লাইন আনুমানিক।
- `apply_patch` এর জন্য `git` লাগে। শেষ প্রান্তে `run_command` Windows-এ `cmd.exe` ব্যবহার করে।
- বড় কোডবেস: আমার টেস্টে ১৪,৬৭৩ ফাইল / ৫৫ লক্ষ লাইন ইনডেক্স হতে কয়েক মিনিট লেগেছে (ডিস্কে ~৫৫০MB)। সাধারণ প্রজেক্টে (কয়েক হাজার ফাইল) কয়েক সেকেন্ড থেকে ১ মিনিটের মধ্যে। প্রথমবারের পর শুধু বদলানো ফাইল আপডেট হয়।
- UI-র এডিটর হালকা: হাইলাইট, অটো-ইন্ডেন্ট, সেভ আছে, কিন্তু অটোকমপ্লিট, ইনলাইন এরর বা ডিবাগার নেই। ৪০০০ লাইনের বেশি ফাইলে হাইলাইট বন্ধ থাকে। বড় এডিট AI দিয়ে করানো, UI দিয়ে দেখা ও ছোট সংশোধনের জন্য।
- UI আমি হেডলেস Chromium-এ চালিয়ে টেস্ট করেছি (এডিট, সেভ, কনফ্লিক্ট, সার্চ, টাস্ক, টাইমলাইন, প্ল্যান, নোট)। Firefox/Safari বা Windows-এ চালিয়ে দেখিনি। কিছু না মিললে জানান।
- একাধিক AI একসাথে একই `~/.codebase_mcp`-এ কাজ করলে SQLite সামলে নেয়, তবে প্রতিটি সার্ভার প্রসেস আলাদা ব্যাকগ্রাউন্ড স্ক্যান চালায়।

## ডিবাগ ও টেস্ট

```bash
python selftest.py                                    # stdio + HTTP + SSE + টার্মিনাল + হার্ডওয়্যার + UI-র API পুরো টেস্ট
python codebase_mcp.py --project . --call search_code '{"query":"login handler"}'   # MCP ছাড়াই একটা টুল চালানো
```
লগ যায় **stderr-এ** (stdout MCP প্রোটোকলের জন্য সংরক্ষিত)। স্টেট ডিরেক্টরি: `~/.codebase_mcp` (`--home` বা `CBMCP_HOME` দিয়ে বদলানো যায়)। ইনডেক্স মুছে নতুন করে শুরু করতে `index.db` মুছুন বা `project_reindex force=true`।

অন্যান্য ফ্ল্যাগ: `--watch-interval N` (ব্যাকগ্রাউন্ড স্ক্যানের ফাঁক, 0 = বন্ধ), `--max-file-kb N`, `--port`, `--host`।
