---
title: AI 智能错题本
emoji: 📚
colorFrom: blue
colorTo: green
sdk: streamlit
app_file: app.py
pinned: false
---

# AI 智能错题本

基于 Hugging Face + Azure Cosmos DB (MongoDB) + Gemini 1.5/3.0 的智能错题管理系统。

## 功能特性
- **智能录入**: 支持拍照上传，AI 自动 OCR 识别题干、答案与解析。
- **多模型切换**: 支持 gemini-3-flash-preview, gemini-2.5-flash, gemini-3.1-flash-lite 等最新模型。
- **多题切分**: 支持一张图内包含多道题目的自动识别与分割。
- **自动打标签**: AI 根据题目内容建议知识点标签。
- **学科自定义**: 支持语文、数学、英语等多学科管理。
- **云端存储**: 数据持久化存储于 Azure Cosmos DB (MongoDB API)。

## 部署说明
1. 部署到 Hugging Face Spaces (选择 Streamlit SDK)。
2. 在 Settings -> Variables and Secrets 中添加以下 Secret：
   - `COSMOS_DB_URL`: Azure Cosmos DB for MongoDB 的连接字符串。
   - `GEMINI_API_KEY`: Google AI Studio 申请的 API Key。

## 本地运行
```bash
pip install -r requirements.txt
streamlit run app.py
```
