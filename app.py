import asyncio
import base64
import io
import logging
import os
import secrets
from pathlib import Path
from typing import Any, Dict, List, Optional

import cv2
import numpy as np
import segmentation_models_pytorch as smp
import timm
import torch
from dotenv import load_dotenv
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from PIL import Image
from torchvision import models, transforms

from chemical_reference import get_chemical_reference
from disease_practices import DISEASE_PRACTICES
from disease_practices_mr import DISEASE_PRACTICES_MR
from disease_translations import DISEASE_INFO_HI, DISEASE_INFO_MR

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("sugarcane-cv-api")

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / ".env")

# Security & Config
API_KEY = os.environ.get("API_KEY", "").strip()
MAX_FILE_SIZE_BYTES = int(os.environ.get("MAX_FILE_SIZE_MB", "10")) * 1024 * 1024
CORS_ORIGINS = [
    o.strip()
    for o in os.environ.get("CORS_ORIGINS", "*").split(",")
    if o.strip()
]


# ---------------------------------------------------------------------------
# Model 1: U-Net (EfficientNet-B0 encoder) - 4-class segmentation
# ---------------------------------------------------------------------------
UNET_CLASSES = {0: "Background", 1: "Brown Rust", 2: "Mosaic", 3: "Red Rot"}
UNET_COLORS = {
    1: (255, 140, 0, 140),   # Brown Rust - orange
    2: (180, 220, 40, 140),  # Mosaic - yellow-green
    3: (220, 40, 40, 140),   # Red Rot - red
}
unet_model = None
unet_transform = transforms.Compose([
    transforms.Resize((256, 256)),
    transforms.ToTensor(),
    transforms.Normalize(mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]),
])

try:
    unet_path = ROOT_DIR / "models" / "unet_efficientnet_b0_final.pth"
    if unet_path.exists():
        unet_model = smp.Unet(
            encoder_name="efficientnet-b0",
            encoder_weights=None,
            in_channels=3,
            classes=4,
            activation=None,
        )
        checkpoint = torch.load(str(unet_path), map_location="cpu", weights_only=False)
        state = checkpoint.get("model_state_dict", checkpoint) if isinstance(checkpoint, dict) else checkpoint
        clean_state = {k[5:] if k.startswith("unet.") else k: v for k, v in state.items()}
        unet_model.load_state_dict(clean_state, strict=False)
        unet_model.eval()
        logger.info("UNet model (unet_efficientnet_b0_final.pth) loaded - 4 classes")
except Exception as e:
    logger.error(f"Failed to load UNet model: {e}")

# ---------------------------------------------------------------------------
# Model 2: EfficientNet-B0 - 3-class classification
# ---------------------------------------------------------------------------
EFF_CLASSES = ["Brown Rust", "Mosaic", "Red Rot"]
eff_model = None
eff_transform = transforms.Compose([
    transforms.Resize((224, 224)),
    transforms.ToTensor(),
    transforms.Normalize(mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]),
])

try:
    eff_path = ROOT_DIR / "models" / "efficientnet_b0_final.pth"
    if eff_path.exists():
        eff_data = torch.load(str(eff_path), map_location="cpu", weights_only=False)
        eff_state = eff_data.get("model_state_dict", eff_data) if isinstance(eff_data, dict) else eff_data
        clean_eff_state = {k.replace("backbone.", ""): v for k, v in eff_state.items()}
        eff_model = models.efficientnet_b0(weights=None)
        eff_model.classifier[1] = torch.nn.Linear(1280, len(EFF_CLASSES))
        eff_model.load_state_dict(clean_eff_state, strict=False)
        eff_model.eval()
        logger.info("EfficientNet-B0 model (efficientnet_b0_final.pth) loaded - 3 classes")
except Exception as e:
    logger.error(f"Failed to load EfficientNet-B0 model: {e}")

# ---------------------------------------------------------------------------
# Model 3: ConvNeXt-Small (last_model.pth) - 8-class classification (384x384)
# ---------------------------------------------------------------------------
CONVNEXT_CLASSES = [
    "Red Rot",
    "Mosaic",
    "Brown Rust",
    "White Grub",
    "Mites",
    "Grassy Shoot Disease",
    "Pyrilla",
    "Eye Spot",
]
convnext_model = None
convnext_transform = transforms.Compose([
    transforms.Resize((384, 384)),
    transforms.ToTensor(),
    transforms.Normalize(mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]),
])

try:
    convnext_path = ROOT_DIR / "models" / "last_model.pth"
    if convnext_path.exists():
        conv_data = torch.load(str(convnext_path), map_location="cpu", weights_only=False)
        conv_state = conv_data.get("model_state_dict", conv_data) if isinstance(conv_data, dict) else conv_data
        convnext_model = timm.create_model("convnext_small", pretrained=False, num_classes=len(CONVNEXT_CLASSES))
        convnext_model.load_state_dict(conv_state, strict=True)
        convnext_model.eval()
        logger.info("ConvNeXt-Small model (last_model.pth) loaded - 8 classes")
except Exception as e:
    logger.error(f"Failed to load ConvNeXt-Small model: {e}")

# ---------------------------------------------------------------------------
# Model 4: ResNet-50 non-crop / non-sugarcane image guardrail
# ---------------------------------------------------------------------------
general_classifier = None
general_categories: List[str] = []
general_transform = transforms.Compose([
    transforms.Resize((224, 224)),
    transforms.ToTensor(),
    transforms.Normalize(mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]),
])

try:
    resnet_cache_path = os.path.expanduser("~/.cache/torch/hub/checkpoints/resnet50-11ad3fa6.pth")
    if os.path.exists(resnet_cache_path):
        general_classifier = models.resnet50(weights=None)
        general_classifier.load_state_dict(torch.load(resnet_cache_path, map_location="cpu", weights_only=False))
        general_categories = models.ResNet50_Weights.DEFAULT.meta["categories"]
    else:
        weights = models.ResNet50_Weights.DEFAULT
        general_classifier = models.resnet50(weights=weights)
        general_categories = weights.meta["categories"]
    general_classifier.eval()
    logger.info("ResNet-50 general image validator loaded")
except Exception as e:
    logger.warning(f"ResNet-50 validator unavailable ({e}); using HSV/skin fallback")

# ---------------------------------------------------------------------------
# Disease Knowledge Base
# ---------------------------------------------------------------------------
DISEASE_INFO = {
    "Brown Rust": {
        "symptoms": "Brown/orange pustules on leaf surfaces, premature drying of leaves, reduced photosynthesis, yellow halos",
        "causes": "Fungal infection (Puccinia melanocephala), favored by humid conditions and moderate temperatures",
        "prevention": "Use resistant varieties, adequate plant spacing, remove crop residues, avoid overhead irrigation",
        "treatment": "Apply fungicides at early disease stage, ensure proper air circulation",
        "syngenta_products": ["Azoxystrobin + Difenoconazole"],
    },
    "Mosaic": {
        "symptoms": "Yellow-green mottling on leaves, stunted growth, reduced yield, irregular chlorotic patches",
        "causes": "Viral infection (Sugarcane Mosaic Virus) transmitted by aphid vectors",
        "prevention": "Use virus-free planting material, control aphid populations, remove infected plants",
        "treatment": "No chemical cure; remove and destroy infected plants, control vector insects",
        "syngenta_products": [],
    },
    "Red Rot": {
        "symptoms": "Reddening of internal tissues, withering of leaves, sour smell from affected stalks, white patches in red tissue",
        "causes": "Fungal infection (Colletotrichum falcatum), waterlogged conditions, wounded stalks",
        "prevention": "Use resistant varieties, proper drainage, avoid injuries during harvesting, hot water treatment of setts",
        "treatment": "Remove infected plants, apply recommended fungicides, avoid ratoon from infected fields",
        "syngenta_products": ["Azoxystrobin + Difenoconazole"],
    },
    "White Grub": {
        "symptoms": "Yellowing and wilting of leaves, drying of crown, stunted cane growth, damaged root system (Humani)",
        "causes": "Soil-dwelling beetle larvae (Holotrichia serrata / Humani) feeding on sugarcane roots",
        "prevention": "Deep summer ploughing, light traps for adult beetles during monsoon, crop rotation",
        "treatment": "Apply Metarhizium anisopliae or recommended soil insecticides (Chlorpyriphos / Imidacloprid) near root zone",
        "syngenta_products": [],
    },
    "Mites": {
        "symptoms": "Silvery or bronze discoloration on leaves, fine webbing on leaf undersides, leaf curling, reduced vigor",
        "causes": "Spider mite infestation (Oligonychus indicus), favored by hot and dry weather",
        "prevention": "Light regular irrigation in summer, remove weeds, avoid excess nitrogen fertilizer",
        "treatment": "Spray acaricides (Spiromesifen, Propargite, or Wettable Sulphur) targeting leaf undersides",
        "syngenta_products": [],
    },
    "Grassy Shoot Disease": {
        "symptoms": "Profuse tillering of thin pale-yellow grass-like shoots from a single stool, narrow leaves, no millable canes",
        "causes": "Phytoplasma infection transmitted by leafhoppers and infected seed setts",
        "prevention": "Use disease-free or tissue-cultured seed canes, hot water treatment (50°C for 2 hrs), avoid ratoon in affected fields",
        "treatment": "Rogue out and destroy infected clumps, control insect vectors with recommended systemic insecticides",
        "syngenta_products": [],
    },
    "Pyrilla": {
        "symptoms": "White waxy coating on leaf undersides, honeydew secretion leading to black sooty mold, leaf yellowing and drying",
        "causes": "Sugarcane leafhopper (Pyrilla perpusilla) sucking plant sap",
        "prevention": "Avoid excess urea, strip lower dry leaves, conserve natural parasitoid Epiricania melanoleuca",
        "treatment": "Conserve biological parasitoids; at economic threshold spray Dimethoate or Imidacloprid",
        "syngenta_products": [],
    },
    "Eye Spot": {
        "symptoms": "Oval to elongated eye-shaped lesions with reddish-brown centers and yellow halos, longitudinal streaks on young leaves",
        "causes": "Fungal infection (Bipolaris sacchari), favored by cool humid weather and morning fog",
        "prevention": "Avoid excess urea, apply balanced potash, maintain 4-5 ft row spacing for airflow",
        "treatment": "Spray Carbendazim, Propiconazole, or Difenoconazole on upper crown leaves",
        "syngenta_products": ["Azoxystrobin + Difenoconazole"],
    },
    "Healthy": {
        "symptoms": "No visible disease symptoms, vibrant green leaves, normal growth",
        "causes": "N/A",
        "prevention": "Continue good agricultural practices, regular monitoring, balanced nutrition",
        "treatment": "No treatment needed",
        "syngenta_products": [],
    },
    "Invalid Image": {
        "symptoms": "The uploaded file does not appear to contain a sugarcane crop or leaf (e.g. human face, animal, machinery, soil, or non-crop object).",
        "causes": "Non-crop or non-leaf image uploaded.",
        "prevention": "Please upload a clear, focused photograph of a sugarcane leaf or pest in good daylight.",
        "treatment": "No diagnosis possible on non-sugarcane subjects.",
        "syngenta_products": [],
    },
    "Disease Not Recognized": {
        "symptoms": "No definitive symptoms of the 8 supported sugarcane diseases/pests were detected.",
        "causes": "May be another uncommon disease, nutrient deficiency, or weather damage.",
        "prevention": "Inspect your sugarcane field regularly and consult your local Krishi Vigyan Kendra (KVK).",
        "treatment": "Supported classes: Red Rot, Mosaic, Brown Rust, White Grub, Mites, Grassy Shoot Disease, Pyrilla, Eye Spot.",
        "syngenta_products": [],
    },
}

CONFIDENCE_THRESHOLD = 0.50
MIN_PRIMARY_LESION_PIXELS = 400
CO_INFECTION_MIN_PIXELS = 250

NON_CROP_KEYWORDS = [
    "dress", "gown", "abaya", "overskirt", "cloak", "jersey", "suit", "jeans", "shirt", "coat",
    "apparel", "cardigan", "kimono", "apron", "trench coat", "vest", "swimming trunks", "bikini",
    "tie", "sock", "shoe", "boot", "sandal", "person", "groom", "wig", "sunglasses", "face",
    "lipstick", "barbershop", "stethoscope", "car", "cab", "truck", "trailer", "tractor", "jeep",
    "wheel", "tire", "motor", "racer", "van", "minibus", "ambulance", "go-kart", "bicycle",
    "motorcycle", "airplane", "aircraft", "boat", "ship", "dog", "cat", "puppy", "kitten", "horse",
    "cow", "ox", "sheep", "lamb", "goat", "elephant", "tusker", "bear", "bird", "cock", "hen", "parrot",
    "lion", "tiger", "leopard", "camel", "pig", "hog", "table", "desk", "dining table", "chair",
    "folding chair", "rocking chair", "barber chair", "bench", "bed", "wardrobe", "screen",
    "monitor", "laptop", "computer", "mirror", "sliding door", "wall clock",
    "television", "cellular telephone", "ipod", "modem", "microwave", "oven", "refrigerator",
    "washer", "pillow", "quilt", "bookcase", "book shelf", "sofa", "studio couch",
    "diaper", "sweatshirt", "miniskirt", "brassiere", "maillot", "sarong", "poncho", "fur coat", "wool",
]

CROP_PEST_KEYWORDS = [
    "centipede", "isopod", "caterpillar", "worm", "beetle", "weevil", "cricket", "grasshopper",
    "leafhopper", "mantis", "mite", "tick", "spider", "ant", "fly", "bee", "moth", "butterfly",
    "slug", "snail", "corn", "ear", "hay", "fungus", "mushroom", "aphid", "locust", "cicada",
]


def get_disease_info_and_practices(disease_name: str) -> tuple:
    if " & " in disease_name:
        parts = [p.strip() for p in disease_name.split(" & ")]
        d1, d2 = parts[0], parts[1]
        info1 = DISEASE_INFO.get(d1, DISEASE_INFO["Healthy"])
        info2 = DISEASE_INFO.get(d2, DISEASE_INFO["Healthy"])
        p1 = DISEASE_PRACTICES.get(d1, {})
        p2 = DISEASE_PRACTICES.get(d2, {})
        combined_info = {
            "symptoms": f"[{d1}] {info1['symptoms']} | [{d2}] {info2['symptoms']}",
            "causes": f"[{d1}] {info1['causes']} | [{d2}] {info2['causes']}",
            "prevention": f"[{d1}] {info1['prevention']} | [{d2}] {info2['prevention']}",
            "treatment": f"[{d1}] {info1['treatment']} | [{d2}] {info2['treatment']}",
            "syngenta_products": list(dict.fromkeys(info1.get("syngenta_products", []) + info2.get("syngenta_products", []))),
        }
        combined_practices = {}
        for k in ("cultural", "mechanical", "biological", "chemical", "timing"):
            combined_practices[k] = list(dict.fromkeys(p1.get(k, []) + p2.get(k, [])))
        return combined_info, combined_practices

    info = DISEASE_INFO.get(disease_name, DISEASE_INFO["Healthy"])
    practices = DISEASE_PRACTICES.get(disease_name, {})
    return info, practices


def get_translated_disease_info(disease_name: str, lang: str = "en") -> Dict[str, Any]:
    if " & " in disease_name:
        parts = [p.strip() for p in disease_name.split(" & ")]
        info1 = get_translated_disease_info(parts[0], lang)
        info2 = get_translated_disease_info(parts[1], lang)
        return {
            "disease_name": disease_name,
            "disease_name_local": f"{info1['disease_name_local']} & {info2['disease_name_local']}",
            "symptoms": f"[{info1['disease_name_local']}] {info1['symptoms']} | [{info2['disease_name_local']}] {info2['symptoms']}",
            "causes": f"[{info1['disease_name_local']}] {info1['causes']} | [{info2['disease_name_local']}] {info2['causes']}",
            "prevention": f"[{info1['disease_name_local']}] {info1['prevention']} | [{info2['disease_name_local']}] {info2['prevention']}",
            "treatment": f"[{info1['disease_name_local']}] {info1['treatment']} | [{info2['disease_name_local']}] {info2['treatment']}",
            "syngenta_products": list(dict.fromkeys(info1.get("syngenta_products", []) + info2.get("syngenta_products", []))),
        }

    d_info = DISEASE_INFO.get(disease_name, DISEASE_INFO["Healthy"])
    result = {"disease_name": disease_name, "disease_name_local": disease_name, **d_info}
    if lang == "mr" and disease_name in DISEASE_INFO_MR:
        mr = DISEASE_INFO_MR[disease_name]
        result.update({k: mr[k] for k in ("disease_name", "symptoms", "causes", "prevention", "treatment") if k in mr})
        result["disease_name_local"] = mr["disease_name"]
    elif lang == "hi" and disease_name in DISEASE_INFO_HI:
        hi = DISEASE_INFO_HI[disease_name]
        result.update({k: hi[k] for k in ("disease_name", "symptoms", "causes", "prevention", "treatment") if k in hi})
        result["disease_name_local"] = hi["disease_name"]
    return result


def is_sugarcane_leaf_image(image: Image.Image) -> tuple:
    try:
        img_np = np.array(image.convert("RGB").resize((256, 256)))
        r, g, b = img_np[:, :, 0].astype(int), img_np[:, :, 1].astype(int), img_np[:, :, 2].astype(int)

        is_skin = (r > g) & (g > b) & (r - g >= 14) & (g - b >= 8) & (r >= 60) & (b < 210)
        skin_ratio = float(np.mean(is_skin))

        is_pure_green = (g >= r + 6) & (g >= b + 6) & (g >= 35)
        green_ratio = float(np.mean(is_pure_green))

        hsv = cv2.cvtColor(img_np, cv2.COLOR_RGB2HSV)
        h, s, v = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
        leaf_ratio = float(np.mean((h >= 22) & (h <= 90) & (s >= 28) & (v >= 28)))

        resnet_top_cats = []
        if general_classifier:
            try:
                t = general_transform(image).unsqueeze(0)
                with torch.no_grad():
                    probs = torch.softmax(general_classifier(t), dim=1)[0]
                    _, top_idxs = torch.topk(probs, 3)
                    resnet_top_cats = [general_categories[idx.item()].lower() for idx in top_idxs]
                if any(any(k in cat for k in NON_CROP_KEYWORDS) for cat in resnet_top_cats) and (
                    leaf_ratio < 0.60 or green_ratio < 0.45
                ):
                    return False, f"Non-crop subject detected: {resnet_top_cats[0]}"
            except Exception as re_err:
                logger.warning(f"ResNet check error: {re_err}")

        has_pest_evidence = any(any(p in cat for p in CROP_PEST_KEYWORDS) for cat in resnet_top_cats)
        if skin_ratio >= 0.10 and skin_ratio > green_ratio:
            if leaf_ratio < 0.02 and green_ratio < 0.01 and not has_pest_evidence:
                return False, "Human subject or skin detected (no plant/pest tissue)"
            return False, "LOW_LEAF_TISSUE: Skin-like or pale non-green tissue detected"

        if leaf_ratio < 0.14 and green_ratio < 0.08:
            return False, "LOW_LEAF_TISSUE: Insufficient plant leaf tissue detected"

        return True, "Valid sugarcane leaf imagery"
    except Exception as e:
        logger.error(f"Error during leaf check: {e}")
        return True, "Check skipped"


def render_unet_overlay(image: Image.Image, pred_mask: np.ndarray) -> Optional[bytes]:
    if pred_mask is None or np.sum(pred_mask > 0) == 0:
        return None
    orig_w, orig_h = image.size
    max_side = max(orig_w, orig_h)
    if max_side > 1024:
        scale = 1024.0 / max_side
        render_w, render_h = int(orig_w * scale), int(orig_h * scale)
        render_img = image.resize((render_w, render_h), Image.Resampling.BILINEAR)
    else:
        render_w, render_h = orig_w, orig_h
        render_img = image

    overlay_base = render_img.convert("RGBA")
    overlay_np = np.zeros((render_h, render_w, 4), dtype=np.uint8)
    mask_resized = cv2.resize(pred_mask.astype(np.uint8), (render_w, render_h), interpolation=cv2.INTER_NEAREST)

    for cls_id, color in UNET_COLORS.items():
        cls_mask = mask_resized == cls_id
        if np.sum(cls_mask) > 0:
            overlay_np[cls_mask] = color
            contours, _ = cv2.findContours(cls_mask.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            edge_layer = np.zeros((render_h, render_w), dtype=np.uint8)
            cv2.drawContours(edge_layer, contours, -1, 255, 1)
            overlay_np[edge_layer > 0] = (max(0, color[0] - 30), max(0, color[1] - 30), max(0, color[2] - 30), 220)

    composite = Image.alpha_composite(overlay_base, Image.fromarray(overlay_np, mode="RGBA"))
    buf = io.BytesIO()
    composite.convert("RGB").save(buf, format="JPEG", quality=85, optimize=True)
    return buf.getvalue()


async def detect_disease_unet(image_bytes: bytes) -> Dict[str, Any]:
    if not unet_model:
        return {"disease": None, "confidence": 0.0, "severity": "low", "detected_classes": {}, "overlay_bytes": None}
    image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    input_tensor = unet_transform(image).unsqueeze(0)
    with torch.no_grad():
        output = unet_model(input_tensor)
    probs = torch.softmax(output.squeeze(0), dim=0).numpy()
    pred_mask = np.argmax(probs, axis=0).copy()
    pred_mask[np.max(probs, axis=0) < CONFIDENCE_THRESHOLD] = 0

    img_np_256 = np.array(image.resize((256, 256)))
    r_256, g_256, b_256 = img_np_256[:, :, 0].astype(int), img_np_256[:, :, 1].astype(int), img_np_256[:, :, 2].astype(int)
    pred_mask[(pred_mask == 3) & (g_256 >= r_256 + 15) & (g_256 >= b_256 + 15)] = 0

    total_pixels = pred_mask.size
    class_counts, avg_confidences, detected_classes = {}, {}, {}
    for cls_id in range(1, 4):
        cls_mask = pred_mask == cls_id
        count = int(np.sum(cls_mask))
        if count > 0:
            class_counts[cls_id] = count
            avg_confidences[cls_id] = float(np.mean(probs[cls_id][cls_mask]))
            detected_classes[UNET_CLASSES[cls_id]] = {
                "pixels": count,
                "ratio": count / total_pixels,
                "confidence": avg_confidences[cls_id],
            }

    if not class_counts:
        return {"disease": None, "confidence": 0.0, "severity": "low", "detected_classes": {}, "overlay_bytes": None}

    dominant_cls = max(class_counts, key=class_counts.get)
    dominant_pixels = class_counts[dominant_cls]
    avg_conf = avg_confidences[dominant_cls]
    affected_ratio = dominant_pixels / total_pixels

    if not ((dominant_pixels >= MIN_PRIMARY_LESION_PIXELS and avg_conf >= 0.60) or (dominant_pixels >= 250 and avg_conf >= 0.80)):
        return {"disease": None, "confidence": 0.0, "severity": "low", "detected_classes": detected_classes, "overlay_bytes": None}

    severity = "high" if affected_ratio > 0.25 else ("medium" if affected_ratio > 0.08 else "low")
    return {
        "disease": UNET_CLASSES[dominant_cls],
        "confidence": round(avg_conf, 3),
        "severity": severity,
        "affected_percent": round(affected_ratio * 100, 1),
        "overlay_bytes": render_unet_overlay(image, pred_mask),
        "detected_classes": detected_classes,
    }


async def detect_disease_efficientnet(image_bytes: bytes) -> Dict[str, Any]:
    if not eff_model:
        return {"disease": None, "confidence": 0.0, "class_probs": {}, "secondary_disease": None, "secondary_conf": 0.0}
    image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    with torch.no_grad():
        probs = torch.sigmoid(eff_model(eff_transform(image).unsqueeze(0)).squeeze(0)).numpy()
    class_probs = {EFF_CLASSES[i]: float(probs[i]) for i in range(len(EFF_CLASSES))}
    sorted_probs = sorted(class_probs.items(), key=lambda x: x[1], reverse=True)
    top_disease, top_conf = sorted_probs[0]
    second_disease, second_conf = sorted_probs[1]
    return {
        "disease": top_disease,
        "confidence": top_conf,
        "class_probs": class_probs,
        "secondary_disease": second_disease if second_conf >= 0.50 else None,
        "secondary_conf": second_conf,
    }


async def detect_disease_convnext(image_bytes: bytes) -> Dict[str, Any]:
    if not convnext_model:
        return {"disease": None, "confidence": 0.0, "class_probs": {}, "secondary_disease": None, "secondary_conf": 0.0}
    image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    with torch.no_grad():
        probs = torch.softmax(convnext_model(convnext_transform(image).unsqueeze(0)).squeeze(0), dim=0).numpy()
    class_probs = {CONVNEXT_CLASSES[i]: float(probs[i]) for i in range(len(CONVNEXT_CLASSES))}
    sorted_probs = sorted(class_probs.items(), key=lambda x: x[1], reverse=True)
    top_disease, top_conf = sorted_probs[0]
    second_disease, second_conf = sorted_probs[1]
    return {
        "disease": top_disease,
        "confidence": top_conf,
        "class_probs": class_probs,
        "secondary_disease": second_disease if second_conf >= 0.30 else None,
        "secondary_conf": second_conf,
    }


# ---------------------------------------------------------------------------
# FastAPI App & Endpoints
# ---------------------------------------------------------------------------
app = FastAPI(
    title="Sugarcane Pest & Disease CV API",
    description="Standalone FastAPI inference API powered by U-Net, EfficientNet-B0, and ConvNeXt-Small (8 sugarcane diseases/pests).",
    version="2.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


@app.middleware("http")
async def api_key_middleware(request: Request, call_next):
    """Enforce X-API-Key on prediction endpoints when API_KEY is configured."""
    if API_KEY and request.url.path in ("/api/predict", "/api/detect") and request.method == "POST":
        provided = request.headers.get("X-API-Key", "")
        if not provided or not secrets.compare_digest(provided, API_KEY):
            return JSONResponse(status_code=401, content={"detail": "Invalid or missing X-API-Key"})
    return await call_next(request)


@app.get("/")
@app.get("/health")
async def health_check():
    return {
        "status": "healthy",
        "service": "Sugarcane Pest & Disease CV API",
        "models": {
            "unet_segmentation": unet_model is not None,
            "efficientnet_b0_3class": eff_model is not None,
            "convnext_small_8class": convnext_model is not None,
            "resnet50_guardrail": general_classifier is not None,
        },
        "supported_classes": CONVNEXT_CLASSES,
        "auth_enabled": bool(API_KEY),
    }


@app.get("/api/diseases")
async def get_diseases(lang: str = "en"):
    result = {}
    for name in DISEASE_PRACTICES.keys():
        translated = get_translated_disease_info(name, lang)
        practices = DISEASE_PRACTICES_MR[name] if (lang == "mr" and name in DISEASE_PRACTICES_MR) else DISEASE_PRACTICES.get(name, {})
        translated["cultural_practices"] = practices.get("cultural", [])
        translated["mechanical_practices"] = practices.get("mechanical", [])
        translated["biological_practices"] = practices.get("biological", [])
        translated["chemical_practices"] = practices.get("chemical", [])
        translated["chemical_reference"] = get_chemical_reference(name)
        translated["spray_timing"] = practices.get("timing", [])
        result[name] = translated
    return result


@app.post("/api/predict")
@app.post("/api/detect")
async def predict_disease(file: UploadFile = File(...)):
    if file.content_type and not file.content_type.startswith("image/"):
        raise HTTPException(status_code=400, detail="Uploaded file must be an image")

    image_bytes = await file.read()
    if len(image_bytes) > MAX_FILE_SIZE_BYTES:
        raise HTTPException(status_code=413, detail=f"Image exceeds max size of {MAX_FILE_SIZE_BYTES // (1024*1024)} MB")

    try:
        pil_img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid or corrupted image file")

    is_leaf, leaf_reason = is_sugarcane_leaf_image(pil_img)
    convnext_precheck = None
    if not is_leaf and leaf_reason.startswith("LOW_LEAF_TISSUE"):
        convnext_precheck = await detect_disease_convnext(image_bytes)
        if convnext_precheck.get("confidence", 0.0) >= 0.80:
            is_leaf = True

    NON_DISEASE_OUTCOMES = ("Invalid Image", "Disease Not Recognized", "Healthy")
    EXTENDED_5_DISEASES = ("White Grub", "Mites", "Grassy Shoot Disease", "Pyrilla", "Eye Spot")

    is_co_infection = False
    primary_disease = "Disease Not Recognized"
    secondary_disease = None
    overlay_bytes = None
    final_disease = "Disease Not Recognized"
    final_severity = "low"
    unet_disease, unet_conf, eff_disease, eff_conf, conv_disease, conv_conf = None, 0.0, None, 0.0, None, 0.0
    unet_result: Dict[str, Any] = {}
    eff_secondary, eff_secondary_conf = None, 0.0

    if not is_leaf:
        final_disease = "Invalid Image"
        primary_disease = "Invalid Image"
    else:
        if convnext_precheck is not None:
            unet_result, eff_result = await asyncio.gather(
                detect_disease_unet(image_bytes),
                detect_disease_efficientnet(image_bytes),
            )
            convnext_result = convnext_precheck
        else:
            unet_result, eff_result, convnext_result = await asyncio.gather(
                detect_disease_unet(image_bytes),
                detect_disease_efficientnet(image_bytes),
                detect_disease_convnext(image_bytes),
            )

        unet_disease = unet_result.get("disease")
        unet_conf = unet_result.get("confidence", 0.0)
        eff_disease = eff_result.get("disease")
        eff_conf = eff_result.get("confidence", 0.0)
        eff_secondary = eff_result.get("secondary_disease")
        eff_secondary_conf = eff_result.get("secondary_conf", 0.0)
        conv_disease = convnext_result.get("disease")
        conv_conf = convnext_result.get("confidence", 0.0)

        if conv_disease in EXTENDED_5_DISEASES and conv_conf >= 0.70:
            final_disease = conv_disease
            primary_disease = conv_disease
            final_severity = "high" if conv_conf >= 0.90 else "medium"
        elif unet_disease in ("Brown Rust", "Mosaic", "Red Rot"):
            final_disease = unet_disease
            final_severity = unet_result.get("severity", "medium")
            primary_disease = unet_disease
            overlay_bytes = unet_result.get("overlay_bytes")
            detected = unet_result.get("detected_classes", {})
            if len(detected) >= 2:
                sorted_classes = sorted(detected.items(), key=lambda x: x[1].get("pixels", 0), reverse=True)
                if sorted_classes[1][1].get("pixels", 0) >= CO_INFECTION_MIN_PIXELS:
                    is_co_infection = True
                    primary_disease, secondary_disease = sorted_classes[0][0], sorted_classes[1][0]
                    final_disease = f"{primary_disease} & {secondary_disease}"
            if not is_co_infection and eff_disease and eff_disease != unet_disease and eff_conf >= 0.70:
                if detected.get(eff_disease, {}).get("pixels", 0) >= 100:
                    is_co_infection = True
                    secondary_disease = eff_disease
                    final_disease = f"{unet_disease} & {eff_disease}"
            if not is_co_infection and eff_secondary and eff_secondary != unet_disease and eff_secondary_conf >= 0.65:
                if detected.get(eff_secondary, {}).get("pixels", 0) >= 100:
                    is_co_infection = True
                    secondary_disease = eff_secondary
                    final_disease = f"{unet_disease} & {eff_secondary}"
        elif conv_disease in ("Red Rot", "Mosaic", "Brown Rust") and conv_conf >= 0.80 and eff_disease == conv_disease and eff_conf >= 0.70:
            final_disease = conv_disease
            primary_disease = conv_disease
            final_severity = "medium"
        else:
            img_np_256 = np.array(pil_img.resize((256, 256)))
            r, g, b = img_np_256[:, :, 0].astype(int), img_np_256[:, :, 1].astype(int), img_np_256[:, :, 2].astype(int)
            green_ratio = float(np.mean((g >= r + 5) & (g >= b + 5)))
            final_disease = "Healthy" if green_ratio >= 0.18 else "Disease Not Recognized"
            primary_disease = final_disease

    ai_predictions = []
    if is_co_infection:
        conf1 = unet_conf if unet_disease == primary_disease else eff_conf
        conf2 = unet_result.get("detected_classes", {}).get(secondary_disease, {}).get("confidence", eff_conf or 0.75)
        ai_predictions = [
            {"disease": primary_disease, "confidence": round(conf1 or 0.85, 3), "severity": final_severity},
            {"disease": secondary_disease, "confidence": round(conf2 or 0.75, 3), "severity": "medium"},
        ]
    elif final_disease not in NON_DISEASE_OUTCOMES:
        best_conf = max(
            unet_conf if unet_disease == final_disease else 0.0,
            eff_conf if eff_disease == final_disease else 0.0,
            conv_conf if conv_disease == final_disease else 0.0,
        )
        ai_predictions = [{"disease": final_disease, "confidence": round(best_conf, 3), "severity": final_severity}]

    disease_info, practices = get_disease_info_and_practices(final_disease)

    overlay_b64 = None
    if overlay_bytes and final_disease not in NON_DISEASE_OUTCOMES:
        overlay_b64 = base64.b64encode(overlay_bytes).decode("utf-8")

    return {
        "disease": final_disease,
        "confidence": ai_predictions[0]["confidence"] if ai_predictions else 0.0,
        "severity": final_severity,
        "is_co_infection": is_co_infection,
        "primary_disease": primary_disease,
        "secondary_disease": secondary_disease,
        "ai_predictions": ai_predictions,
        "overlay_image_base64": overlay_b64,
        "symptoms": disease_info["symptoms"],
        "causes": disease_info["causes"],
        "prevention": disease_info["prevention"],
        "treatment": disease_info["treatment"],
        "cultural_practices": practices.get("cultural", []),
        "mechanical_practices": practices.get("mechanical", []),
        "biological_practices": practices.get("biological", []),
        "chemical_practices": practices.get("chemical", []),
        "chemical_reference": get_chemical_reference(final_disease),
        "spray_timing": practices.get("timing", []),
    }
