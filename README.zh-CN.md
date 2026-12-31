<div align="center">

<img src="https://raw.githubusercontent.com/Lourdhu02/Lannotex/main/docs/assets/logo.svg" width="88" alt="Lannotex logo">

# Lannotex

**不卡顿、不联网、不收费的图像标注工具。**<br>
矩形框、多边形和分类 · 任意尺寸图像 · 默认离线 · MIT 许可证

[English](README.md) · **简体中文** · [日本語](README.ja.md)

[![PyPI](https://img.shields.io/pypi/v/lannotex?color=37b8a5)](https://pypi.org/project/lannotex/)
[![Python](https://img.shields.io/badge/python-3.11%20%E2%80%93%203.14-3776ab)](https://lourdhu02.github.io/Lannotex/getting-started/installation/)
[![Platforms](https://img.shields.io/badge/Windows%20%C2%B7%20macOS%20%C2%B7%20Linux-supported-555)](https://github.com/Lourdhu02/Lannotex/releases)
[![License: MIT](https://img.shields.io/github/license/Lourdhu02/Lannotex?color=37b8a5)](https://github.com/Lourdhu02/Lannotex/blob/main/LICENSE)

<img src="https://raw.githubusercontent.com/Lourdhu02/Lannotex/main/docs/assets/demo.gif" width="860" alt="在 Lannotex 中绘制矩形框和多边形，保存后切换到下一张图像">

</div>

Lannotex 是一款用于为计算机视觉模型标注训练图像的桌面应用。整个数据集保存在您磁盘上的一个
SQLite 文件中，可导出为训练代码直接使用的格式，在让其他工具变慢的大图和高密度图像上依然流畅。
界面支持简体中文、日本語和 English，默认跟随系统语言。

```bash
uv tool install lannotex && lannotex
```

## 为什么选择 Lannotex

- **高密度图像也不卡。** 编辑的开销只取决于您改动的那个形状，而不是整张图。一张有 200 个形状的
  图像，过去每次松开鼠标会卡住 6 秒，现在只需 **0.2 毫秒**。任何一次编辑超过 16 毫秒，CI 就会失败。
- **图像尺寸不再是问题。** 放大到超过预览时，Lannotex 会一次性构建并缓存瓦片金字塔。一张
  **9 亿像素**的 TIFF 重新打开只需 **98 毫秒**、占用 **196 MB** 内存，而完整解码需要 2.7 GB。
- **不会丢失工作。** 每次编辑在 250 毫秒内写入恢复草稿，保存是事务性的，撤销历史在崩溃后依然保留。
  自相交的多边形和面积为零的矩形框会在写入数据集之前被拒绝。
- **点一下，轮廓就出来。** 智能多边形使用在您本机运行的 Segment Anything 模型：点击对象即可得到轮廓，
  再点几下进行细化，按 Enter 添加。可选安装（`pip install "lannotex[ai]"`），不会上传任何内容。
- **完全免费，也完全私密。** 所有导出格式、桌面版安装包和团队审阅功能都是 MIT 许可。无需账号，
  无遥测，无许可证密钥，没有付费版。

## 安装

```bash
uv tool install lannotex   # 推荐，隔离安装
lannotex
```

也可以使用 `pipx install lannotex` 或 `python -m pip install lannotex`。每个
[Release](https://github.com/Lourdhu02/Lannotex/releases) 都附带 Windows、macOS 和 Linux 的独立安装包，
已内置 Python 和 Qt，无需额外安装。支持 Python 3.11–3.14。

## 60 秒创建第一个数据集

1. **创建项目**并选择流程：*分类*、*目标检测*、*分割*或*组合流程*。每种流程只显示它需要的工具。
2. **导入文件夹**（`Ctrl+I`）。支持 JPEG、PNG、WebP、TIFF 和 BMP，图像原地引用，不会被复制。
3. **添加标签**，然后开始绘制：`B` 矩形框，`P` 多边形（`Enter` 完成），`V` 选择和编辑。
4. **保存并下一张**：`Ctrl+Enter`。自动保存和恢复草稿始终在后台运行。
5. **导出**为训练代码需要的格式。

所有快捷键都可以重新设置。界面语言可在“帮助 → 键盘与偏好设置”中切换。

## 导出为模型需要的格式

```bash
lannotex export ./dataset ./out --format "YOLO boxes" --split
```

会生成可直接用于 `yolo train` 的 `data.yaml`，以及按文件名哈希划分、可复现的 train/val/test 集合。
每次导出都会报告跳过了哪些内容以及原因，而不是悄悄丢弃。

还支持导出 **Pascal VOC**、**COCO JSON**、**YOLO segments**、**LabelMe JSON**、**分类 CSV** 和无损的
**原生 JSONL**；可导入 COCO、YOLO、VOC、LabelMe 和原生 JSONL，格式自动识别。

## 命令行

```bash
lannotex new ./dataset                       # 创建项目
lannotex analyze ./dataset                   # JSON 健康报告
lannotex validate ./dataset --strict         # 检查数据集，有问题则以退出码 1 结束，适合 CI
lannotex export ./dataset ./out --format "YOLO boxes" --split
```

命令行输出和导出文件始终使用英文，脚本和数据集在任何语言环境下行为一致。

## 隐私

个人项目完全不发起任何网络请求。团队模式只连接您输入的主机地址。

## 文档与参与

- [文档](https://lourdhu02.github.io/Lannotex/)（英文） · [从 LabelMe 迁移](https://lourdhu02.github.io/Lannotex/migrate-from-labelme/) · [从 LabelImg 迁移](https://lourdhu02.github.io/Lannotex/migrate-from-labelimg/) · [路线图](https://lourdhu02.github.io/Lannotex/ROADMAP/)
- 欢迎提交 Issue 和 Pull Request，也欢迎改进中文翻译：译文位于
  `src/lannotex/locale/lannotex_zh_CN.ts`，方法见 [CONTRIBUTING.md](CONTRIBUTING.md#translations)。
- 如果 Lannotex 对您有帮助，请点一个 ⭐，让更多人看到它。

MIT 许可证 · [LICENSE](LICENSE)
