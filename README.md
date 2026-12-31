# 国家统计局宏观数据平台

[English](README.en.md) · [设计与计划](项目设计与计划.md) · [历史验收](任务验收规则（历史规则）.md)

本地双语网页支持选表、手动或定时采集、断点续采和原文预览。每张表采集全部可用期间、地区和指标。预览筛选只改变显示范围。

当前版本将原始 JSON 归档到 `data/archive/`，使用 SQLite 保存任务、索引和导入结果。命令行默认只归档，加 `--import` 才清洗入库。

## 本地启动

使用 Python 3.14（已测 3.14.7）。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python server.py
```

打开 [本地网页](http://127.0.0.1:8000)。仓库不含 `data/`，请单独备份。运行 `python catalog.py` 可离线查看已保存的目录。

## 目标架构（规划中）

先在本地开发和验证，再将同一套系统部署到云端。云端直接从国家统计局采集，授权用户通过同一网页查询和导出 CSV。所有运行数据库统一使用 PostgreSQL，原始 JSON 单独归档。

![四层目标架构。蓝色箭头表示调用，绿色箭头表示数据流。](docs/architecture.zh.svg)

当前优先验证[全站目录与小样本采集](项目设计与计划.md#n07)。[PostgreSQL 迁移](项目设计与计划.md#n02)尚未启动，[云端部署](项目设计与计划.md#n09)暂缓。
