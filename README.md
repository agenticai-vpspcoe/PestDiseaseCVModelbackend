---
title: Sugarcane Pest & Disease CV API
emoji: 🌿
colorFrom: green
colorTo: emerald
sdk: docker
app_port: 7860
---

# Sugarcane Pest & Disease CV API (FastAPI)

Standalone FastAPI inference backend for sugarcane disease & pest detection supporting **8 classes** plus **Healthy**, **Invalid Image** (non-crop guardrail), and **Co-infection** detection.

## Models Included (`models/`)
- `unet_efficientnet_b0_final.pth` — U-Net (EfficientNet-B0 encoder) 4-class lesion segmentation (`Background`, `Brown Rust`, `Mosaic`, `Red Rot`)
- `efficientnet_b0_final.pth` — EfficientNet-B0 3-class classification (`Brown Rust`, `Mosaic`, `Red Rot`)
- `last_model.pth` — ConvNeXt-Small (`384x384`) 8-class classification (`Red Rot`, `Mosaic`, `Brown Rust`, `White Grub`, `Mites`, `Grassy Shoot Disease`, `Pyrilla`, `Eye Spot`)
- ResNet-50 — Non-crop / non-sugarcane image guardrail

## API Endpoints
- `GET /health` — Health & loaded model status
- `POST /api/predict` (alias `POST /api/detect`) — Multipart image upload (`file`), optional query `?lang=en|mr|hi`, optional header `X-API-Key`
- `GET /api/diseases?lang=en|mr|hi` — Full disease & treatment knowledge base
- `GET /docs` — Interactive Swagger UI

### Example `curl` Request
```bash
curl -X POST "https://your-api-url/api/predict?lang=en" \
  -H "X-API-Key: your-secret-api-key" \
  -F "file=@leaf.jpg"
```

## Local Development
```bash
pip install -r requirements.txt
uvicorn app:app --host 0.0.0.0 --port 8000
```

## Pushing to GitHub (with Git LFS for `.pth` models)
Because `models/last_model.pth` (~198 MB) exceeds GitHub's 100 MB standard file limit, `.gitattributes` is preconfigured for **Git LFS**:
```bash
git init
git lfs install
git add .
git commit -m "Initial FastAPI Sugarcane CV Backend"
git branch -M main
git remote add origin https://github.com/agenticai-vpspcoe/PestDiseaseCVModelbackend.git
git push -u origin main
```

## Free & Secure Deployment (Recommended: Hugging Face Spaces)
1. Create a free Space at https://huggingface.co/new-space → choose **Docker** SDK (Blank).
2. Connect/push this repository (Free tier includes **16 GB RAM**, **2 vCPU**, **50 GB disk**, and **automatic HTTPS**).
3. In **Space Settings → Variables and secrets**, add:
   - `API_KEY`: a strong random secret key
   - `CORS_ORIGINS`: your frontend URL (e.g. `https://your-app.vercel.app`)
