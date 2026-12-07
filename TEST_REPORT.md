# Windows 验收报告

日期 2026-12-07。验证环境为 Windows 11、Python 3.12.10、pytest 9.2.0、PySide6 6.12.1 和 PyInstaller 6.22.3。

## 自动化验证

完整测试结果为 **37 项通过，1 项跳过**。所有可执行用例均使用临时 Vault 和临时数据库。

| 范围 | 结果 |
| --- | --- |
| 初始化与快照 | 完整 ZIP 导入、检测本地差异、保留个人笔记及 .obsidian、保留发布原始字节 |
| 导入与版本 | 根目录及包装目录、重复导入和重复安装、基础版本不匹配、跳跃确认、清单和 payload 哈希错误 |
| 预览与冲突 | 普通更新、同名新增冲突、本地修改、文件缺失、已是最新、过期预览、Diff 和手动合并 |
| 路径安全 | ZIP Slip、非法 Windows 路径、ZIP 符号链接、大小写冲突、未声明 payload、Windows 目录联接及配置目录保护 |
| 文件事务 | 写入异常恢复、临时写入时退出、替换之后退出、回滚时退出、恢复前的个人修改保护及进程互斥 |
| 备份与回滚 | 校验原始字节与哈希、回滚本次新增、保护更新后修改以及同目录个人笔记 |
| CLI 与 GUI | CLI 通过初始化、导入、Diff、更新、回滚和历史测试。桌面端通过预览、冲突确认、更新、回滚和路径记忆测试，另用 Windows 原生 Qt 渲染复验中文界面 |
| 知识补充 | 无基线导入、跨笔记知识点去重、疑似冲突确认、编辑后仅添加新内容、追加校验、回滚及旧数据库迁移均通过。V1.1 与 1.1 标签兼容已复验 |
| 真实 V1.1 与 V1.2 ZIP | 跳过。工作区缺少两份发布 ZIP 及旧 update_vault.py，无法核对真实目录、旧脚本逻辑或真实包兼容性 |

合成夹具包含中文路径、空格、UTF-8 BOM、CRLF 和附带更新脚本。真实包测试入口为 tests/test_engine.py 中的 test_real_release_zip_pair，输入配置参见 README.md。

## Windows 打包

build_exe.bat 成功生成 dist\ObsidianVaultManager\ObsidianVaultManager.exe 及 _internal 依赖目录。

EXE SHA-256 为 837BC60A7D0CC19D8FC04D2A399E098D1645A5FF1E05323B12FF03A9BB585377。

此前的独立 EXE 启动检查受 Windows 应用程序控制策略阻止。本轮确认新版 EXE 已包含知识补充模块，启动和补充流程使用源码在 Windows 原生 Qt 界面及 CLI 验证。
