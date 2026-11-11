import os

# 无 GPU 的虚拟显示下 QtWebEngine 会段错误，强制使用软件渲染
os.environ.setdefault("LIBGL_ALWAYS_SOFTWARE", "1")

from aqt import run

run()
