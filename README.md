# pairwise-region-screenshot

## 领域

应用开发

## 主题

区域截图与多屏抓取

## 说明

坐标按屏幕原点、多屏按目标显示器、复制按选区裁剪。

## 目录

- `desktop/__init__.py`
- `desktop/regionshot.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_regionshot.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
