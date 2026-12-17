# 数据格式与接口

## 目录

全部在 `data/` 下，纯 JSON，可以直接看、直接备份、直接拷走：

    data/
    ├── <会话 id>.json          一局对话
    ├── stories/<故事 id>.json   故事模板
    ├── snapshots/<会话 id>/     存档点，每个会话留 10 份
    ├── memory/<会话 id>.json    长期记忆索引缓存，删掉会重建（不进备份）
    ├── covers/                 封面原图
    │   └── thumbs/             160px 缩略图，列表用
    ├── totals.json            用量累计（跨重启保留）
    └── settings.json          模型、Key、参数、档位、身份库（含明文 API Key，别外传）

会话 id 是 12 位十六进制串，由后端生成。

## 会话 JSON

    {
      "id": "298b5362d9b3",
      "title": "雨夜",
      "created": 1794259817,
      "turn": 7,
      "mode": "rp",
      "story_id": "65af52ef42e0",
      "user_name": "我",
      "user_role": "夜班护士，手上有一道旧疤。",
      "world": "旧城，常年下雨。",
      "rules": "用户自己加的额外要求",
      "opening": "开场那一段正文",
      "summary": "更早剧情的压缩摘要",
      "compressed_upto": 12,
      "pending_character": null,
      "characters": [
        {"name": "甲", "role": "守灯人，话少，记仇。", "state": "此刻的状态",
         "history": ["最近的变化"], "voice": "vivian", "style": "冷淡",
         "talkativeness": 30}
      ],
      "status": {
        "present": ["甲"], "away": ["丙"],
        "location": "某酒馆", "time": "深夜",
        "relations": "戒备", "items": {"甲": "湿伞、铜钥匙"}, "goal": "等他先开口"
      },
      "facts": [
        {"fact": "钥匙到了甲手里", "state": "active", "turn": 3, "subject": "钥匙"},
        {"fact": "她左手腕有疤", "state": "active", "turn": 5, "subject": "手动", "manual": true}
      ],
      "messages": [
        {"role": "user", "content": "我推门进去。"},
        {"role": "assistant", "narrator": "旁白",
         "lines": [{"speaker": "甲", "text": "台词"}, {"speaker": "乙", "text": "另一句"}],
         "reasoning": "模型这轮的思考过程（可选，只折叠显示，不进上下文）"}
      ],
      "lore": [{"keys": "某酒馆", "content": "城南的酒馆，老板欠甲一条命。",
                "order": 3, "depth": 0, "turn": 2}]
    }

facts 里 state 为 resolved 的是被取代的旧说法：注入和面板都只用 active，它留着只是备查。
同一件事不会再记两遍——比较时先去掉空格和标点，一字不差的直接复活原条目并刷新 turn；
一条被另一条完整包含的（「丈夫出差第7天」被「丈夫出差第7天，还有23天」包含）也算重复，
留信息全的那条。manual 为 true 的是你从面板手填的，跟模型自己记的走同一本账，
只是上限放宽（手填 200 条，自动记账 40 条封顶），合并时也优先保留。

character 的 state 和 history 由模型每轮的「【变化】」维护；第 0 个角色决定 ai_name 和 ai_role。voice、style、talkativeness 是用户在角色卡上设的，模型不覆盖；老数据缺 talkativeness 时按 50 读。

一般模式下 assistant 消息只有 narrator。角色扮演模式下多一个 lines 数组，每个开口的角色一条
{"speaker", "text"}，按发言顺序排；渲染时一人一个气泡。旧的单发言人数据用 speaker + content，
读取时两种都兼容。

assistant 消息还可能带 `reasoning`：模型这轮交出的思考文本，最多 6000 字。只有推理模型和界面请求
成功时才有，旧会话没有这个字段；它只给界面折叠看，不进下一轮上下文和摘要，也不算正文。

assistant 消息还可能带 `swipes` 和 `swipe`：`swipes` 是候选数组，每项只有处理正文需要的字段
（content / narrator / speaker / lines / reasoning），`swipe` 是当前候选下标（0 起）。消息本身
仍保存当前候选的同一份正文。旧会话没有这两个字段。切换候选只改正文相关字段，不碰 status /
facts / characters / turn / snap。

世界书条目可以带 `order`（优先级，-99..99，默认 0）和 `depth`（插入位置，0..20，默认 0；
0 表示最前，N 表示倒数第 N 条消息前）。接口保存时会把两者夹到范围内，老条目缺字段按 0 处理。
`turn` 是自动攒出的词条所属轮次，分叉时用来筛掉还没发生的设定。

status.items 是 {人名: "东西、东西"}；模型写成没有归属的一串时退回字符串，界面上标「（公共）」。

compressed_upto 是压缩游标：小于它的消息已经进了 summary。消息本身不删，所以分叉、导出、全文搜索
都还能读全文。

compress 是统计块 {times, dropped, dropped_tokens, updated_at}。dropped 记的是**现在有多少条不在
上下文里**，等于游标值，不是累计折叠次数——撤回和重写会把游标往回退甚至清零，累加会一路虚高。

## 用量累计

data/totals.json 记两类数字，同一套键（calls / prompt_tokens / completion_tokens / cached_tokens /
cost / ms）：

- 顶层是启动以来的全局累计，跨重启保留
- by_session 按会话分开存，键是会话 id，只留最近 40 局

面板读的是 by_session 里当前这一局的数。混着全局的算，别的会话烧掉的 token 会算到你头上。

pending_character 是角色数满时暂存的新人 {"name", "role"}，等用户在弹窗里决定换谁进来。

## 分叉

POST /api/sessions/<sid>/branch {"index": n}

深拷贝原会话，换新 id，标题加「（分支）」，messages 只留 [:n+1]，原会话不动。含 n 那一条，所以两种落点都对：在你的话上分叉，新会话等一条回复；在 AI 的话上分叉，接着往下写。

分叉点之后的东西不能带过去，否则新对话会"剧透"：

- turn 退回到分叉那条消息记录的轮次（每条 assistant 消息带 turn 字段）
- facts 只留 turn 严格小于该轮次的（facts 的 turn 记在本轮开始前，比消息的 turn 小 1）
- lore 只留 turn 小于该轮次的；没有 turn 字段的老条目保留
- summary 清空、compressed_upto 归零：摘要写的是已经被撤销的剧情，留着模型会接着它往下写
- status 与 characters[].state 按消息快照恢复。每条 assistant 消息带一份 snap（当时的 status 与每人 state），
  回滚取剩下消息里最新的那份；一份都没有就清空。不这么做的话，场景和状态都是增量叠加的，重发后会停在
  被撤销那一轮

## 故事 JSON

结构和会话基本一致，只是没有 messages、status、facts、summary。它在「开新局」时被复制成新会话的初始设定。角色表沿用会话里的字段，所以话痨值和音色/语气也随故事保存、导出、导入。

导出的故事文件在外层带 `"kind": "daimian-story"` 和 `"version": 1`，里面是故事字段的字符串、
`characters` 和 `lore`；id、封面、时间戳不带。导入只认这个 kind，新建 id，字段按白名单读取，
世界书按保存时的规则清洗（order / depth 保留）。封面需要另行设置。文件同时带 SillyTavern
V2 的 `spec` / `data` 字段，可直接作为角色卡导入 SillyTavern；多角色时以第一个角色为主卡。

封面三个字段：

    "cover": "20261112144152-0aac75.jpg",
    "cover_prompt": "夜雨的旧城，一个黑发女人站在露台上",
    "cover_history": [
      {"name": "145645-eb8997.jpg", "prompt": "同一个人的另一张"},
      {"name": "145857-65e521.jpg", "prompt": ""}
    ]

cover 只存文件名，路径由 DATA_DIR 推，换机器能跑。cover_history 最多 6 条，新的在前；
每一项是 **`{name, prompt}` 对象**而不是字符串——换回旧图时提示词要跟着回去，不然
「再生成一次」就丢了当初那句。`prompt` 可能是空串（早期记录没有）。
引用的文件不在时读出来是空串，界面上不会出现破图。

## settings.json

    {
      "provider": "ollama",
      "model": "dmtx/qwen3.5-9b-abliterated:latest",
      "providers": {
        "deepseek": {"base_url": "...", "api_key": "sk-..."}
      },
      "writing": {"narrator_min": 40, "line_max": 280, "context_limit": 8000},
      "writing_version": 1,
      "mode": "rp",
      "reasoning": "medium",
      "creativity": "standard",
      "tier": "basic",
      "backup": {"enabled": false, "every_minutes": 1440, "keep": 30},
      "prices": {"deepseek-flash": [1.00, 4.00, 0.02, "CNY"]},
      "prices_deleted": [],
      "image": {"url": "", "timeout": 180},
      "memory": {"enabled": false, "model": "nomic-embed-text", "top_k": 3},
      "speech": {"mode": "stream", "model": "models/qwen3-custom.tmod",
                 "device": "auto", "voice": "vivian",
                 "voices": "旁白=vivian\n*=vivian",
                 "styles": "害羞=说话很小声，害羞，结巴"},
      "personas": [
        {"name": "林晚", "role": "夜班护士", "state": "当前好感度：40/100",
         "voice": "vivian", "style": "温柔"}
      ]
    }

image 是生图的 ComfyUI 配置，url 留空会回退到 LT_COMFY 环境变量。
backup 的旧字段 every_hours 读到会自动乘 60 迁移成 every_minutes；prices_deleted 记默认单价表里被删掉的模型名。
memory 是长期记忆开关、本地 Ollama 嵌入模型和每次带回的条数；它的索引缓存放在 `data/memory/`，见 CONFIG.md。
speech 是朗读配置，交给常驻的 vox 合成进程（rp/vox_worker.py），见 CONFIG.md。

voices 是「角色=音色」表，按角色换内置发音人；styles 是「风格名=自然语言描述」表，
风格交给模型的 instruct 参数，同一个音色能换语气（害羞、气势汹汹这类）。
角色卡上的 voice / style、以及会话上的 user_voice / user_style 优先于这两张表，
表里留空的那一项才回落到表和全局音色。

personas 是「我的身份库」：每项 `{name, role, state, voice, style}`，按 name 去重（同名覆盖），
最多 40 条；name 60 字、role 4000 字、state 2000 字、voice/style 40 字。不写进会话或故事，
只在设定面板套用、或新开一局时传进本次的 user_* 字段。还原写作参数（POST /api/writing/reset）不碰它。

prices 是用户在设置里改过的模型单价，只存覆盖项，没动过的模型仍走 config.py 的 `PRICES` 默认表。
值是 [输入, 输出, 缓存命中, 币种]，每百万 token，币种是 CNY 或 USD。每个模型自带币种不折算，
面板按当前模型挑符号。DeepSeek 填的是空闲时段价，高峰代码里翻倍；其它厂商不分时段。

totals.json 的累计费用按币种分开记（`cost_by_cur`），混着加会把 $ 和 ¥ 加成一个数。
面板把整本账并排写出来，多种币种时显示成 `¥3.2 + $0.5`，不做换算。

写文件时先写临时文件再 os.replace，断电不会留下半个 JSON。备份打包时 api_key 会被清空；
长期记忆索引不进备份。自动备份在数据签名与最新一份相同时跳过，不会产生同内容的重复包。

## HTTP 接口

会话与故事：

    GET    /                              首页
    GET    /favicon.ico                  浏览器默认图标请求，重定向到 SVG 图标
    GET    /api/sessions                  会话列表（只带元信息）
    POST   /api/sessions                  新建会话，可带 story_id / auto_opening
    GET    /api/sessions/<sid>            读完整会话
    PUT    /api/sessions/<sid>            改设定（会先存快照）
    DELETE /api/sessions/<sid>            删除
    POST   /api/sessions/<sid>/clear      清空消息
    POST   /api/sessions/<sid>/compress   手动触发压缩
    POST   /api/sessions/<sid>/character-pick   角色满时换人，落定 pending_character
    GET    /api/stories                   故事列表
    POST   /api/stories                   新建故事
    POST   /api/stories/import            导入导出的故事 JSON（新建一份）
    POST   /api/stories/import-card       导入 SillyTavern 角色卡（multipart，必须带 X-Card-Upload 头）
    GET    /api/stories/<id>/export.json  导出故事：设定 / 角色 / 世界书（同时是 SillyTavern V2 卡）
    GET    /api/stories/<id>              读故事
    PUT    /api/stories/<id>              改故事
    DELETE /api/stories/<id>              删故事
    POST   /api/stories/<id>/cover        上传封面（multipart，必须带 X-Cover-Upload 头）
    POST   /api/stories/<id>/cover/gen    用 ComfyUI 生封面，可传 prompt / negative
    POST   /api/stories/<id>/cover/undo   撤回到上一张
    GET    /api/stories/<id>/cover/job    查一次生图进度（前端每两秒问一次）
    GET    /api/stories/<id>/cover/list   封面管理：当前 + 历史
    POST   /api/stories/<id>/cover/pick   把历史里的某张设为封面
    POST   /api/stories/<id>/cover/drop   删掉某张封面（连图）
    GET    /covers/thumbs/<name>          封面缩略图（列表用，160px）
    GET    /covers/<name>                 封面图本体

消息控制：

    POST   /api/sessions/<sid>/rewind     从某条消息重写
    PUT    /api/sessions/<sid>/message    就地编辑某条消息
    POST   /api/sessions/<sid>/swipe      切换一条 AI 回复的候选（index + to）
    POST   /api/sessions/<sid>/branch     从某条分叉出新会话
    POST   /api/sessions/<sid>/commit_partial   把停下来的半段当正式回复存下

流式生成（SSE）：

    POST   /api/chat                      发一条消息并生成；swipe=true 时给最新一条 AI 回复换候选
    POST   /api/chat/stop                 喊停正在生成的那一轮（断流不算停）
    POST   /api/sessions/<sid>/opening    生成开场白
    POST   /api/enhance                   单项设定生成

配置与维护：

    GET    /api/search                    全文搜索，?q= 至少两个字，?limit= 上限 200
    GET    /api/config                    当前模型、模式、参数、档位、身份库
    GET    /api/personas                  我的身份库列表
    POST   /api/personas                  存一条身份（同名覆盖）
    DELETE /api/personas/<name>           删掉一个身份
    POST   /api/writing                   保存写作参数 / 模式 / 思考强度 / 档位
    POST   /api/memory                    保存长期记忆开关 / 嵌入模型 / 检索条数
    GET    /api/models                    本地可用模型
    POST   /api/model                     切换模型
    GET    /api/providers                 提供方列表（Key 不回显）
    POST   /api/providers/<pid>           保存提供方配置
    GET    /api/sessions/<sid>/snapshots  存档点列表
    POST   /api/sessions/<sid>/snapshots/<name>/restore   回滚到某个存档点
    DELETE /api/providers/<pid>           删掉一个自建提供方
    POST   /api/writing/reset             写作参数恢复默认
    GET    /api/sessions/<sid>/export.md  导出成 Markdown
    POST   /api/sessions/import           把导出的 JSON 装回来，开一份新会话
    POST   /api/sessions/<sid>/lore/promote   把这一局的词条固化到故事模板
    POST   /api/sessions/<sid>/facts      手动增删事实账本（action: add / delete）
    GET    /api/backups                   备份列表与定时配置
    POST   /api/backups                    立即备份
    GET    /api/backups/<name>            下载备份
    POST   /api/backups/<name>/restore    还原这份备份
    DELETE /api/backups/<name>            删除备份
    PUT    /api/backup-config              定时备份：enabled / every_minutes / keep
    GET    /api/image-config              生图用的 ComfyUI 地址与超时
    PUT    /api/image-config              保存生图配置
    GET    /api/prefs/<block>             导出单价表 / 音色表 / 风格表，block 是 prices / voices / styles
    POST   /api/prefs/<block>             导入上面那份 json，先校验再存
    GET    /api/image-workflow             导出当前 ComfyUI 工作流 json
    POST   /api/image-workflow             导入工作流，先校验再落盘，旧的留 .bak
    GET    /api/speech-config             语音配置，同时报解释器和模型在不在
    PUT    /api/speech-config             保存语音配置（换插件后立刻重新加载）
    POST   /api/speech                    把一段文字念成 wav 直接返回，不落盘

还原的三个要点：

1. 先把当前数据打一个 -beforerestore 的保险包，点错了还能退回来
2. 备份里的 api_key 是被抹掉的，写回前用还原前的 Key 补上，否则点一次还原云端 Key 就没了
3. 还原完调 load_settings() 重新读配置，不然磁盘上的 settings.json 回来了、进程里还是旧值

解压只接受 data/ 下、以 .json 结尾的条目，路径做 normpath 后必须落在 DATA_DIR 里，挡掉 zip slip。

## 错误约定

业务错误统一返回 {"error": "中文说明"}，前端直接显示。常见状态码：

    400  参数不合法
    404  会话/故事/备份不存在
    409  该会话正在生成中
    500  后端异常（写文件失败、模型调用失败）

## SSE 事件

    {"type": "speaker", "name": "甲"}
    {"type": "thinking", "chars": 128}
    {"type": "delta", "content": "正文增量", "chars": 42}
    {"type": "retry", "attempt": 2, "max": 3, "reason": "内容太短"}
    {"type": "done", "attempts": 1, "context_tokens": 1830, "context": {...},
     "message_count": 4, "turn": 3, "characters": [...]}
    {"type": "error", "message": "生成失败", "attempts": 3, "raw": "..."}

delta 事件的字段名是 content，不叫 delta；thinking 只带累计字数 chars，不带原文。
final 是内部事件，不会出现在 SSE 里。

/api/enhance 走另一条流，事件只有这三种：

    {"type": "delta", "content": "增量", "chars": 12}
    {"type": "result", "field": "world", "name": "", "attempts": 1, "data": {...}}
    {"type": "error", "message": "生成失败", "attempts": 3, "raw": "..."}
