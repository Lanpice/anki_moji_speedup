![预览图](docs/md_img.png)

主页：https://ankiweb.net/shared/info/131403862

## 开发

依赖使用 [uv](https://docs.astral.sh/uv/) 管理：

```bash
uv sync            # 创建虚拟环境并安装依赖
uv run debug.py    # 以调试模式启动 Anki
```

打包使用 `./deploy.sh`。