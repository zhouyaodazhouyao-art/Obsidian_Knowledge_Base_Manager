# Obsidian 知识库更新管理器

本地 Windows 工具，可将完整发布 ZIP 导入为版本基线，预览并安装增量 ZIP，备份和回滚更新。GUI 和 CLI 共用 Python 引擎与每个 Vault 的 SQLite 数据库。

## 安装与启动

需要 Windows 和 Python 3.11 或更高版本。已取得打包产物时，直接运行分发目录内的 ObsidianVaultManager.exe。

从源码运行时，在项目目录打开 PowerShell 并执行以下命令。

    python -m venv .venv
    .\.venv\Scripts\python.exe -m pip install -r requirements.txt
    .\start.bat

命令行模式只依赖 Python 标准库。GUI 使用 PySide6 Essentials。

## 知识补充

把要补充的 UTF-8 Markdown 笔记压缩成 ZIP。选择已有 Vault 后，通过「选择 ZIP」或拖拽导入，可以直接预览，无需先建立发布基线。程序按标题下的段落、列表项和句子提取知识点，在当前 Vault 的 Markdown 笔记中查重。

- **重复**会跳过，预览可看到匹配的现有笔记。
- **新增**默认勾选添加，可按知识点跳过。
- **疑似重复或冲突**会显示两边内容，需逐条选择添加、跳过或编辑后添加。例如一句话既重复已有事实又补充了新参数，可以在编辑区只保留新参数。

相似度在本地计算，主要使用文字重叠，因此换了大量措辞的同义表述可能需要人工识别。确认后只添加入选内容，同路径笔记追加，原来的文件字节会备份，新增路径会建立 Markdown 文件。发布版本及发布快照保持原样。通过「回滚」可撤回最近一次发布更新或知识补充。

CLI 先用 import 查看知识点编号、包指纹和预览令牌。用 supplement-preview 刷新，再用 supplement-apply 合入。对待确认的条目，使用 --include、--skip 或 --edit 指定知识点编号。--edit 还需指定保存该知识点新文本的 UTF-8 文件。

    python -m vault_manager --vault "D:\我的知识库" import "D:\发布\知识补充.zip"
    python -m vault_manager --vault "D:\我的知识库" supplement-preview FINGERPRINT
    python -m vault_manager --vault "D:\我的知识库" supplement-apply FINGERPRINT TOKEN --skip 2 --edit 3 "D:\要补充的内容.md"

## 发布更新

1. 选择已有 Vault。桌面应用会记住上一次成功打开的路径。
2. 选择「导入完整发布 ZIP」，输入与增量清单中的 base 对应的版本标签。纯数字版本可带 V 前缀，例如 V1.1 与 1.1 可互认。应用保存独立快照并展示本地差异，Vault 文件保持原样。应用自动识别完整 ZIP 的一层公共包装目录。ZIP 根目录本身只有一个笔记子目录时，填写斜杠指定 ZIP 根目录。
3. 选择或拖入增量 ZIP，查看文件状态与 UTF-8 Markdown 逐行差异。处理所有冲突和缺失文件后才能更新。可保留本地、确认使用新版，或分别查看发布基线、本地及新版，在编辑区手动合并。
4. 选择「备份并更新」，核对目标版本后确认。完成后可在历史版本查看安装时间、快照、备份位置和受影响的文件。
5. 最近一次发布更新或知识补充可回滚。应用检查写入路径在操作后是否出现改动，发现改动时会列出路径并停止。由更新创建的文件会在回滚时移除，仍含个人文件的目录会保留。

手动合并编辑器以 UTF-8 保存文本。使用 CLI 的 merge 参数可传入外部编辑器生成的原始字节。自动三方合并属于第二阶段。

## 命令行

以下命令演示 V1.1 到 V1.2 的更新。将包指纹替换为 import 输出的指纹值。

    python -m vault_manager --vault "D:\我的知识库" init "D:\发布\V1.1.zip" V1.1
    python -m vault_manager --vault "D:\我的知识库" import "D:\发布\V1.2.zip"
    python -m vault_manager --vault "D:\我的知识库" diff <包指纹> "文档/主题.md"
    python -m vault_manager --vault "D:\我的知识库" update <包指纹>
    python -m vault_manager --vault "D:\我的知识库" rollback --yes

版本跳跃需用 allow-jump 确认。重新打开已导入的增量包可用 preview。update 支持重复指定 keep、use-incoming 和 merge 来处理不同路径。

    python -m vault_manager --vault "D:\我的知识库" update <包指纹> --keep "笔记/保留.md" --use-incoming "笔记/接受新版.md" --merge "笔记/合并.md" "D:\合并结果.md"
    python -m vault_manager --vault "D:\我的知识库" baseline
    python -m vault_manager --vault "D:\我的知识库" history
    python -m vault_manager --vault "D:\我的知识库" logs
    python -m vault_manager --vault "D:\我的知识库" status
    python -m vault_manager --vault "D:\我的知识库" recover

在子命令前加 --json 可取得结构化结果。命令行路径来自清单时应使用正斜杠。更多选项见 python -m vault_manager --help。

## 备份与恢复

每个 Vault 的数据库位于 %LOCALAPPDATA%\ObsidianVaultManager 下的独立子目录。status、历史版本和操作完成提示均可查看具体路径。备份按操作编号和路径记录，保存原始文件字节及更新前后的原始 SHA-256。发布快照保存完整发布 ZIP 和后续增量包的发布内容，即使用户保留本地或手动合并，也按发布包原文推进快照。

引擎先加锁，并在 SQLite 中持久化全部备份和文件更新计划。更新时为每次写入记录状态，在目标同目录写临时文件后原子替换。完成所有文件的字节校验后，提交发布快照和版本指针。

进程退出后，重新打开 Vault 会尝试恢复到中断操作之前的状态。CLI 可显式运行 recover。若中断期间有文件被个人编辑，应用会保留这些内容并列出路径。先把个人编辑另存，再将该文件恢复到日志中的写入前或写入后版本，随后可重试恢复。

## 测试与打包

    .\.venv\Scripts\python.exe -m pytest -q
    .\build_exe.bat

配置真实发布包集成测试时，设置以下 PowerShell 环境变量并再次运行 pytest。测试只读取两个 ZIP，把 Vault 和状态数据库放在临时目录。完整 ZIP 的 Vault 子目录有歧义时，可设置 OVM_REAL_BASE_PREFIX。用空字符串表示 ZIP 根目录。

    $env:OVM_REAL_BASE_ZIP = 'D:\发布\V1.1.zip'
    $env:OVM_REAL_PATCH_ZIP = 'D:\发布\V1.2.zip'
    .\.venv\Scripts\python.exe -m pytest -q -k real_release_zip_pair

打包输出 dist\ObsidianVaultManager。分发时保留整个目录，包括 EXE 同级的 _internal。协议细节见 [PACKAGE_SPEC.md](PACKAGE_SPEC.md)，验收记录见 [TEST_REPORT.md](TEST_REPORT.md)。
