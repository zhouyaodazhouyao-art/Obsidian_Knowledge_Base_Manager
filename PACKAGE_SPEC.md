# Obsidian ZIP 导入协议

## 发布增量包

增量包使用 ZIP。manifest.json 与 payload 处于同一级，可位于 ZIP 根目录，也可像下面这样放在一层包装目录内。

    V1.2 MaaS/
      manifest.json
      payload/
        MaaS/服务目录.md
        MaaS/容量计划.md
      update_vault.py

附带文件和脚本的路径也参加 ZIP 安全校验，更新只读取清单和声明的 payload 文件。

## Manifest

UTF-8 JSON，可带 BOM。以下 SHA-256 字段为占位值。

    {
      "version": "V1.2",
      "base": "V1.1",
      "files": [
        {
          "path": "MaaS/服务目录.md",
          "before": "<旧版内容的 SHA-256>",
          "after": "<新版内容的 SHA-256>"
        },
        {
          "path": "MaaS/容量计划.md",
          "before": null,
          "after": "<新增内容的 SHA-256>"
        }
      ]
    }

| 字段 | 约定 |
| --- | --- |
| version | 目标发布版本标签 |
| base | 基础发布版本标签，须与本地当前发布版本对应 |
| files | 非空数组，一个路径对应一项 |
| files[].path | 使用正斜杠分隔的 Vault 相对路径，须与 payload 条目名称完全匹配 |
| files[].before | 旧发布快照的规范化 SHA-256，新增时为 null |
| files[].after | payload 内目标内容的规范化 SHA-256 |
| schema_version | 可选整数，省略时按 1 处理，当前支持 1 |
| package_id | 可选字符串，同一 Vault 中不可用于不同包 |
| module | 可选字符串，显示模块名称 |
| published_at | 可选字符串，推荐 ISO 8601 日期或时间 |

其他可选字段可保留用于后续扩展。哈希使用 64 位十六进制，可用大写或小写。规范化按字节处理，依次移除文件开头的一个 UTF-8 BOM、将字节序列 CRLF 替换为 LF，再计算 SHA-256。安装和备份仍使用原始字节。对应 Python 表达式如下。

    hashlib.sha256(content.removeprefix(b"\xef\xbb\xbf").replace(b"\r\n", b"\n")).hexdigest()

应用校验 before 与当前发布快照，再独立比较本地文件。before 为 null 和路径已有不同的本地内容时是同名冲突。本地文件规范化哈希已等于 after 时跳过写入。普通更新和手动解决冲突均保留独立的原版发布快照。

包指纹基于 base、version 和排序后的清单，包括 payload 原始字节的哈希。导入相同指纹会复用记录。已安装的目标版本拒绝再次安装。回滚后允许重新安装相同发布包。

对纯数字版本标签，可带 V 前缀，按点分隔的数字比较，禁止降级和等价版本。例如 V1.1 到 V1.3 会标记为版本跳跃。校验通过的跳跃需要明确确认。纯数字标签比较时忽略开头的 V 或 v，例如 V1.1 等同于 1.1。含其它文字的版本按原标签匹配。

## 知识补充包

补充包可以是普通的 Markdown ZIP，ZIP 内的 UTF-8 .md 文件作为补充素材，路径用作目标笔记路径。附带程序和其他类型的文件不参与导入。普通 ZIP 的子目录按原样保留。

也可以使用清单格式。将 manifest.json 和 payload 放在 ZIP 根目录或同一层包装目录内，省略 base 或将其设为 null。files 每项必须写 path，可写 after 校验 payload。只接受声明的 UTF-8 Markdown 文件。补充包清单里的 version 或 before 不用于版本校验或文件替换。base 为有效字符串时，走发布增量校验。

预览以当前 Vault 的 Markdown 为准。标题提供上下文，段落、列表项及完整句子作为候选知识点。代码块、表格等保留为块，文件开头的 YAML 属性不参加内容匹配。相同文本在忽略列表标记、普通加粗、空白及句末句号差异后可跳过。相似文字及不同参数的候选需要人工确认。未读到的本地 Markdown 会在预览提醒。纯本地匹配可能漏掉同义改写。

每包 Markdown 总大小最多 32 MiB，知识点最多 3,000 条。单次 Vault 扫描最多 120,000 条知识点和 128 MiB Markdown。确认后只创建或追加预览中的目标笔记，沿用文件备份、恢复、审计和回滚，发布快照和版本号保持原样。

## ZIP 与路径限制

- ZIP 最多 20,000 个条目，声明的解压总大小最多 1 GiB，单文件最多 64 MiB，Manifest 最多 4 MiB。
- 拒绝绝对路径、反斜杠、上级目录、Windows 设备名、非法字符、重解析点、符号链接、加密条目、重复条目、大小写冲突及文件与目录重名。
- 禁止更新 .obsidian。使用完整 ZIP 建立基线时跳过 .obsidian 文件。
- payload 文件必须在 Manifest 中声明，缺失、未声明或哈希错误的 payload 都会使包校验失败。
- 当前增量协议只支持新增和替换。回滚可以移除相应更新所新增的文件。
- package 中的脚本、程序和其他附带文件不会被执行。
