# 代面

当前版本 **1.71**。

本地跑的长篇角色扮演写作工具。故事设定和对话分离：故事是模板，同一个故事可以开无数局对话，每局继承设定并各自演化。

后端 Flask，前端原生 ES modules，**没有构建步骤**：改一行 CSS 刷新页面就生效。数据全在本地 JSON 文件里，没有数据库。

## 快速开始

需要一个跑得动的模型。默认走本地 Ollama：

```bash
ollama serve
ollama pull dmtx/qwen3.5-9b-abliterated
# 长期记忆需要（可选，设置里打开长期记忆）
ollama pull nomic-embed-text
```

然后起服务。Windows 一键起（自动建 `.venv`、装依赖，都齐了就直接起）：

```powershell
.\start.ps1
```

头一次跑如果提示脚本被禁止执行，套一层：

```powershell
powershell -ExecutionPolicy Bypass -File .\start.ps1
```

常用参数：`-Port 5001` 换端口，`-Stop` 先干掉占着端口的旧进程，`-Reinstall` 强制重装依赖。

不想用脚本就手动来：

```bash
pip install -r requirements.txt
python lt.py
```

打开 http://127.0.0.1:5000 。换端口用环境变量，PowerShell 写法：

```powershell
$env:PORT=8080; python lt.py
```

cmd 写法是 `set PORT=8080 && python lt.py`。

连云端也行：设置 → 文本模型里填 OpenAI 兼容的 base_url 和 Key。DeepSeek 填 `https://api.deepseek.com/v1` + `deepseek-chat`，两者都是 OpenAI 兼容协议，不需要额外代码。

自检（五秒左右；只探测本机 Ollama，不发其它网络请求）：

```bash
python check.py
```

## 怎么用

左边两栏：**故事**和**对话**。故事是原始模板（角色、世界观、开场白），点「用这份设定再开一局」在同一个人设上开新对话。故事改了不影响已经开始的对话，只会把新角色回流进去。

对话里按 `Enter` 发送，`Shift+Enter` 换行。每条 AI 回复可以重写、就地编辑、从这条分叉出一条新时间线。刷新页面会回到上次待的那一页、那个对话。

顶栏那一行是当前局面：`主角：甲　在场：乙、丙　不在场：丁`。点任意一个名字弹出这个角色此刻的状况、物品和最近发过的话。

正文和历史会自动压缩；聊久了超出上下文限制时，早期内容被压成摘要，不需要手动清。

每个会话在**一般模式**（AI 当叙述者）和**角色扮演模式**（在场角色各自发言）里选一种，模式固定在会话上，故事里可以预设，开新局之后还能改；具体行为见 [功能说明](docs/FEATURES.md)。

## 文档

- [功能说明](docs/FEATURES.md)：每种模式、角色状态、物品账本、压缩、分叉、备份、搜索的完整行为，以及已知限制
- [架构与模块职责](docs/ARCHITECTURE.md)：分层、一次对话的完整请求流程、每个文件在干什么
- [可配参数](docs/CONFIG.md)：写作参数、能力档位、备份、全部范围与落点
- [提示词与状态块](docs/PROMPTS.md)：system 怎么拼、状态行三档格式、事实账本、在场判定
- [数据格式与接口](docs/DATA.md)：会话 JSON 字段、SSE 事件、全部 HTTP 路由
- [开发与自检](docs/DEVELOPMENT.md)：check.py 的结构、加功能的约定、调试方法
- [更新记录](docs/CHANGELOG.md)：按版本记的功能与修复
