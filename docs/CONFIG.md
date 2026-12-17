# 可配参数

所有可配项都在 `rp/config.py`，界面上的输入框范围由同一张常量表决定；`check.py` 第 66 组对登记在 `_UI_IDS` 里的键核对「常量 / 界面 min-max / 代码引用」三层是否一致，没登记的键不会报（见 DEVELOPMENT.md）。

## 写作参数（设置 → 写作）

存在 `settings.json` 的 `writing` 里，界面 id 见下表。

| 键 | 默认 | 范围 | 作用 | 界面 |
| --- | --- | --- | --- | --- |
| `narrator_min` | 40 | 10 ~ 300 | 旁白段落最少字数 | `#w-narrator-min` |
| `narrator_max` | 100 | 20 ~ 600 | 旁白段落最多字数 | `#w-narrator-max` |
| `line_min` | 120 | 10 ~ 1200 | 每个角色一份，最少字数 | `#w-line-min` |
| `line_max` | 280 | 60 ~ 2000 | 每个角色一份，最多字数 | `#w-line-max` |
| `context_limit` | 8000 | 2000 ~ 60000 | 上下文预算（token） | `#w-context` |
| `keep_recent` | 16 | 4 ~ 60 | 压缩后保留最近多少条 | `#w-keep` |
| `max_characters` | 4 | 1 ~ 10 | 一局里最多几个角色 | `#w-chars` |
| `auto_roles` | 1 | 0 ~ 4 | AI 补设定时顺手起几个角色；0 = 不起，用 `{主角}` 指代 | `#f-roles`（AI 补设定弹窗） |
| `gen_role_min` | 120 | 40 ~ 800 | 角色卡最少字数，换档位自动填 | `#w-gen-role-min` |
| `gen_role_max` | 180 | 60 ~ 1500 | 角色卡最多字数 | `#w-gen-role-max` |
| `gen_world_min` | 200 | 40 ~ 800 | 世界观最少字数 | `#w-gen-world-min` |
| `gen_world_max` | 300 | 60 ~ 2000 | 世界观最多字数 | `#w-gen-world-max` |
| `gen_open_min` | 160 | 40 ~ 800 | 开场白最少字数 | `#w-gen-open-min` |
| `gen_open_max` | 240 | 60 ~ 1500 | 开场白最多字数 | `#w-gen-open-max` |
| `summary_chars` | 400 | 150 ~ 2000 | 每段压缩摘要的字数上限 | `#w-summary` |
| `language` | `zh` | `zh` / `en` | 正文语言；模型按它写，不看你的输入语言 | `#language-seg` |
| `style` | 空 | 空 或 ≤60 字 | 叙事风格：内置预设或自己写一句，空 = 不干预 | `#w-style` |
| `rating` | `全年龄` | `全年龄` / `成人向` | 内容尺度：决定能写到哪 | `#w-rating` |

`language` / `style` / `rating` 不走数值夹取：`language` 只认 `zh` / `en`，`style` 是自由文本（空串合法，最长 60 字，内置预设见 `STYLE_PRESETS`），`rating` 只认 `全年龄` / `成人向`。`auto_roles` 在「AI 补设定」弹窗里改（`#f-roles`），不在设置面板的写作节里。

字数这四个值怎么落到 prompt 上，按模式分两种：

| 模式 | 旁白 | 每个角色 | 整轮上限 |
| --- | --- | --- | --- |
| 一般 `normal` | —— | —— | `narrator_max + line_max`（合成一段，不拆） |
| 角色扮演 `rp` | `narrator_min ~ narrator_max` | `line_min ~ line_max` 各一份 | `narrator_max + line_max × 人数` |

人数取角色表里的总数，不是只在场的。同一个区间还会写进最后一条 user 消息的尾巴，
内容和 rules 文件里的一致，不会出现文件说一套、尾巴说另一套。

这四个数是**区间**，不是目标值：低于下限算没写完，高于上限算替用户往下写。
程序不会按输入长短替你改这个区间；短输入的抑制靠规则文件里的文字提示
（`DENSITY_HINT`），不改数字。

`gen_role_*` / `gen_world_*` / `gen_open_*` 是「AI 补设定」三类各自的目标字数，
互不影响。它们和 `context_limit`、`keep_recent`、`summary_chars` 一样，**换档位时会被
该档的默认值重写**——手改只在当前档位有效，换个档位就按新档重填。

档位决定人设能注入多少字（`role_chars`），写超了注入时会被截断，所以角色卡区间
贴着它算。三类按篇幅比例分：角色卡是基准，世界观 ×1.67、开场白 ×1.33——世界观
要铺时代地点规则，开场白要留出第一段互动，都比一张卡长。

| 档位 | 角色卡 | 世界观 | 开场白 |
|---|---|---|---|
| 初级 | 120~180 | 200~300 | 160~240 |
| 标准 | 240~360 | 400~600 | 320~480 |
| 高级 | 320~520 | 533~866 | 426~693 |

换档位时这三个数被重写，和换上下文预算同一个动作——和 `context_limit` 一样，
手改只在当前档位有效。

切能力档位时 `context_limit` 会被该档位的默认值覆盖——档位就是靠这个定义预算的。手改之后又切了档位，改的会被冲掉。反过来，档位抬高之后，之前被压缩掉的会话如果在新预算里装得下，游标会自动退回 0、摘要是清掉的（`_reclaim_context`），原文重新进上下文。

## 能力档位（`TIER_LIMITS`）

档位不是界面参数，是 `config.py` 里的一张表，切档位等于查表。

| 项 | 初级 `basic` | 标准 `standard` | 高级 `advanced` | 为什么 |
| --- | --- | --- | --- | --- |
| `context` | 8000 | 16000 | 32000 | 窗口决定能塞多少 |
| `history_msgs` | 16 | 40 | 0（不限） | 长历史对小模型是纯噪音 |
| `role_chars` | 200 | 400 | 0（不截断） | 设定越长越容易串味 |
| `facts` | 6 | 12 | 24 | 账本是连贯性的关键，但读多了会抄 |
| `anchor_every` | 8 | 15 | 24 | 小模型更健忘，要更勤地重插人设 |
| `attempts` | 3 | 3 | 2 | 格式容易坏的模型多给一次 |
| `summary` | 400 | 800 | 1600 | 每次压缩的摘要字数上限；上下文越大一次压掉的越多 |
| `cells` | 8 | 14 | 20 | 一个角色最多维护几个状态格；格多每轮要重抄，小模型会漏项 |

`0` 是「不限」而不是「零」：`history_msgs=0` 表示不按条数裁，`role_chars=0` 表示不截断。界面上这两处会显示「当前档位不限制长度」而不是「0 字」。

截断不会拦腰砍字，`clip()` 优先断在句号、分号、换行上。

## 备份（设置 → 备份）

| 键 | 默认 | 范围 | 说明 |
| --- | --- | --- | --- |
| `enabled` | false | — | 是否定时备份 |
| `every_minutes` | 1440 | 5 ~ 20160 | 每隔多少分钟一次（5 分钟 ~ 14 天） |
| `keep` | 30 | 1 ~ 30 | 最多留几份，超出删最旧的 |

旧版本存的是 `every_hours`，读到会自动乘 60 迁移过来。定时线程每 60 秒重读一次配置，改完不用重启。
到点后先比较当前数据文件的大小/mtime 签名与最新一份备份：相同就跳过，只有确实变了才打包，避免同内容的自动包把旧存档挤出保留份数。

## 长期记忆（设置 → 长期记忆）

存在 `settings.json` 的 `memory` 里，默认关闭。它只检索已经压进摘要的旧对话，索引缓存在 `data/memory/<会话 id>.json`，不是唯一数据，删掉会重建；它也不进备份。

| 键 | 默认 | 范围 | 作用 | 界面 |
| --- | --- | --- | --- | --- |
| `enabled` | false | — | 是否在系统提示词里加入旧事检索 | `#mem-enabled` |
| `model` | `nomic-embed-text` | 最多 80 字 | 本地 Ollama 的嵌入模型名 | `#mem-model` |
| `top_k` | 3 | 1 ~ 8 | 每次最多带回几条旧片段 | `#mem-topk` |

固定参数在 `rp/memory.py`：约 500 字一片，余弦相似度低于 0.25 的不取，每批最多送 16 片去嵌入，索引最多保留最近 512 个切片。嵌入走 `OLLAMA_HOST` 的 `/api/embed`，需要先：

````
ollama pull nomic-embed-text
```

Ollama 没开、模型不在或返回格式不对时只记一条警告，60 秒内不再试；当前这一轮仍然用摘要和最近历史，聊天不受影响。保存设置会立即清掉失败冷却，方便装好模型后马上重试。

## 生图（设置 → 生图）

封面走本机 ComfyUI。两个字段：

- `url`：ComfyUI 地址。留空就回退到 `LT_COMFY` 环境变量，再不行才用 `http://127.0.0.1:8188`
- `timeout`：单张超时秒数，30～1200，默认 180。快卡三十几秒就出，慢卡往上加

工作流固定读项目根目录的 `moss_workflow_api.json`，节点号写在 `rp/covers.py` 顶部（4 正向、5 负向、6 尺寸、7 种子、30 保存）。换工作流这五个号大概率要跟着改。

## 语音（设置 → 语音）

朗读走 [vox-tts](https://pypi.org/project/vox-tts/)：C++ 引擎，不依赖 torch，权重 mmap 自单个 `.tmod`
文件。它只出到 Python 3.13 的轮子，而主程序一般跑 3.14，所以两个解释器并存：

```
pip install vox-tts                                     # 用 3.13 那个 pip
python -m vox.build --model <HF 目录> --dtype bf16 --quant q8 -o models/x.tmod
```

第一次要念的时候，主程序拉起一个常驻子进程 `rp/vox_worker.py`，之后靠 **stdin/stdout 管道**跟它说话。
不用 vox 自带的 `serve`：它的 HTTP 接口只认预先注册的风格名，内置发音人调不动。
实测加载 2.5 秒，一句 6.3 秒的音频合成 3.2 秒，首包 0.18 秒。

```json
"speech": {
"mode": "stream",
"python": "",
"model": "models/qwen3-custom.tmod",
"device": "auto",
"threads": 0,
"voice": "vivian",
"idle": 120,
"voices": "",
"styles": ""
}
```

- `mode`：`stream` 边生成边读，`manual` 点消息上的按钮才念
- `python`：装了 vox-tts 的解释器，留空自动找 3.13（vox 只出到 3.13 的轮子）
- `model`：`.tmod` 路径，相对项目根
- `device` / `threads`：设备（只认 `auto`/`gpu`/`cpu`，写别的会静默退回 CPU）和线程数，0 让引擎自己定
- `voice`：默认音色；内置 aiden、dylan、eric、ono_anna、ryan、serena、sohee、uncle_fu、vivian
- `idle`：空闲多少秒把子进程收下来，0 = 不收。它占着几 GB 显存
- `voices`：角色名 -> 音色，一行一个 `角色=vivian`，`*` 兜底
- `styles`：风格名 -> 自然语言描述，一行一个 `害羞=说话很小声，结巴`，交给模型当 instruct

改了模型或解释器，保存时会把旧进程停掉，下一句按新配置重起。

## 模型单价（设置 → 文本模型 → 模型单价）

上下文面板的「上轮费用 / 累计费用」按人民币估算，读的是这张表。出厂默认写在 `config.py` 的 `PRICES`，
用户在设置里改过的部分存进 `settings.json` 的 `prices`，覆盖默认值。

输入框一行一条：

```
deepseek-chat 0.27 1.10 0.07
gpt-4o 2.50 10.00 1.25
```

三个数依次是输入、输出、命中缓存的输入，单位是每百万 token。末尾可以再跟一个币种（`CNY` / `USD`），
不写就是人民币。

**每个模型自带币种，不做汇率折算**：国内厂商标人民币原价，OpenAI / Anthropic 标美元原价。
面板按当前模型挑符号，所以 $ 和 ¥ 不会混着算——累计费用也是按币种分开记的。

DeepSeek 按调用时刻分档：工作日 9:00-12:00、14:00-18:00 是高峰，价格翻倍（周末全天空闲），
所以表里填的是**空闲时段**价。面板按每轮实际发生的时刻判档，同一局从空闲跑到高峰，后面的轮次会
贵一倍，上轮费用那行会标「（高峰）」。这条只对 DeepSeek 生效，gpt 这类一天一个价。

模型名走前缀匹配，长名字优先：`gpt-5-mini` 排在 `gpt-5` 前面，否则 mini 会按旗舰价算。
一条都对不上时面板显示「未配单价」，不写 0。

厂商调价就改这里，存完下一轮生效。历史累计不会跟着重算——每轮用的是哪个模型没留档，
改价只影响之后的。

## 模型与提供方

`settings.json` 里 `provider` / `model` 记当前选择，`providers` 存自定义提供方：

```json
{
  "provider": "custom1",
  "model": "uncensored",
  "providers": {
    "custom1": {
      "label": "apiiasemcensura",
      "base_url": "https://api.apiiasemcensura.com/v1",
      "api_key": "sk-...",
      "models": ["uncensored"]
    }
  }
}
```

Ollama 是内置提供方，不需要存 Key；模型列表来自 `GET /api/models` 实时查询本地 Ollama，不在列表里的名字不会显示（以免选中一个不存在模型就 404）。

**关于写盘**：`persist_settings()` 会把内存里的整份配置写回磁盘。命令行小脚本（`python -c`）从不调用 `load_settings()`，内存里全是默认值，直接写会把用户真实的 providers、Key、写作参数一起抹掉。所以 `config.py` 有一个 `_loaded` 标记：没加载过的进程只写它真正改过的那项，其余沿用磁盘原值。**新增任何写 settings.json 的代码路径，必须走 `persist_settings()`，不要自己 `os.replace`。** 身份库 `personas` 也在这份配置里，`reset_settings()`（写作参数还原默认）不碰它。

## 环境变量

| 变量 | 作用 |
| --- | --- |
| `OLLAMA_HOST` | 本机 Ollama 地址，默认 `http://127.0.0.1:11434`；模型列表和长期记忆嵌入都走它 |
| `PORT` | 监听端口，默认 5000 |
| `LT_DATA_DIR` | 数据目录，默认 `data/`；`check.py` 用它指到临时目录 |
| `LT_BACKUP_DIR` | 备份目录，默认 `backups/`；`check.py` 同样指到临时目录 |
| `LT_LOG_DIR` | 事件日志目录，默认 `logs/`；已进 .gitignore |
| `LT_COMFY` | ComfyUI 地址，默认 `http://127.0.0.1:8188` |
| `LT_COVER_TIMEOUT` | 封面生图超时秒数，默认 180，下限 30；设置页填了非默认值时以设置页为准，否则这个变量覆盖默认值 |

## 前端本地存储

| key | 内容 |
| --- | --- |
| `rp-theme` | 亮色 / 暗色 |
| `rp-font` | 字号档位 |
| `rp-draft:<会话 id>` | 该会话未发送的输入草稿 |
| 视图与上次停留的会话 | 刷新后回到原位置 |
