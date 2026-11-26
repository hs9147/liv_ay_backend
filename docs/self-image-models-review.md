# 자체 모델 그림 체크포인트 검토 (2026-11-27)

자체 모델(어드민 전용) 그림은 집 PC의 SD WebUI Forge(`https://ai.cho-fam.com/sd`)가 그린다. 체크포인트는 PC의 `C:\livay-models\sd`에 두고, 화풍별 칸은 `env.production.yaml`의 `SELF_IMAGE_CHECKPOINT*`로 정한다. 같은 장면(노에·하루·예린 셀카)을 모델마다 그려 비교했다.

## 칸 배치

| 칸 | 체크포인트 | 이유 |
|---|---|---|
| 애니 (`SELF_IMAGE_CHECKPOINT`) | animagine-xl-4.0-opt | 그대로 |
| 실사 (`SELF_IMAGE_CHECKPOINT_REALISTIC`) | 후보군(선호순): zavychromaxl_v80, leosamsHelloworldXL_helloworldXL70, DreamShaperXL_Turbo_v2_1 | 후보군으로 운영(쉼표로 적고, 아래 장부에서 그 그림 종류를 잘한다고 적힌 후보로 그림). DreamShaper는 세미리얼 칸에서 실사로 나와 옮겨 옴. majicMIX는 SD1.5라 크기·설정이 달라 뺌(이후 삭제) |
| 세미리얼 (`SELF_IMAGE_CHECKPOINT_SEMI_REALISTIC`) | realcartoonXL_v6 (확정) | 매끈하고 살짝 그림 같은 2.5D로 실사·애니 사이에 가장 맞음 |

터보 체크포인트(이름에 `turbo`)는 어느 칸에 있든 8단계·CFG 2·DPM++ SDE Karras로 그린다(`_self_image_profile`).

## 실사 후보 장부

`app/shared/self_model.py`의 `SELF_IMAGE_LEDGER`에 후보마다 잘하는 것(`good`)·못하는 것(`weak`)을 그림 종류(character, closeup, cover, scene, background)로 적는다. 고르는 순서: 잘한다고 적힌 후보 → 못한다고 적히지 않은 후보 → 첫 후보. 같은 조건이면 env에 적은 순서(선호순)를 따른다. 그림마다 `self image realistic: <체크포인트> for <종류> (<이유>)`가 로그에 남는다. 결과를 보고 장부와 이 문서를 함께 고친다. 확인한 것만 적는다.

| 후보 | 잘함 | 못함 | 메모 |
|---|---|---|---|
| zavychromaxl_v80 | character, closeup, cover | — | 사용자 실사 선호(2026-11-27). 다듬은 실사 인물. 첫 후보라 미확인 종류(장면·배경)도 맡음 |
| leosamsHelloworldXL_helloworldXL70 | character, closeup, cover | — | 동양인 얼굴이 가장 자연스럽고 깔끔함 |
| DreamShaperXL_Turbo_v2_1 | (미확인) | — | 터보라 빠름. 낮은 CFG라 부정 프롬프트가 약함 |

## 모델별 결과

| 모델 | 형식 | 결과 | 결정 |
|---|---|---|---|
| Animagine XL 4.0 | SDXL | 캐릭터 설정을 잘 따름. 체형을 따로 막지 않으면 몸매가 강조됨 | 애니 칸 |
| DreamShaper XL Turbo v2.1 | SDXL 터보 | CFG가 낮아 부정 프롬프트가 약하고 결과가 실사에 가까움 | 실사 칸 |
| RealVisXL V5.0 | SDXL | 피부 결을 거칠게 그려 동양인 인물이 실제보다 나이 들어 보임. 실사는 DreamShaper, 동양인 실사는 LEOSAM이 맡아 남는 용도가 없음 | **삭제** |
| LEOSAM HelloWorld XL 7.0 (중국 작가) | SDXL | 동양인 얼굴이 가장 자연스럽고 깔끔함 | 실사 후보군 |
| majicMIX realistic v7 (중국 작가) | SD1.5 | 동양인 얼굴은 좋으나 어려 보이고, 512×768이라 해상도가 낮고 옷 지시를 덜 따름. SDXL 칸들과 크기·설정이 달라 들어갈 칸이 없고, 동양인 실사는 ZavyChroma·LEOSAM이 맡음 | **삭제** |
| ZavyChroma XL v8 | SDXL | 세미리얼로 지시해도 다듬은 실사에 가까움 | 실사 후보군 1순위(사용자 선호) |
| RealCartoon XL v6 | SDXL | 매끈한 2.5D, 실사와 애니 사이 | 세미리얼 칸 |

받은 곳: LEOSAM `misri/leosamsHelloworldXL_helloworldXL70`, majicMIX `digiplay/majicMIX_realistic_v7`, ZavyChroma `misri/zavychromaxl_v80`, RealCartoon `jzli/realcartoonXL-v6`(모두 Hugging Face 재업로드, 원본 Civitai). 라이선스는 원본 Civitai 페이지 조건을 따른다. 상업 이용 전에 원본 조건을 다시 확인한다.

XXMix_9realistic SDXL(중국 작가)은 diffusers 형식만 있어 Forge에 바로 넣을 수 없어 제외. Kolors(Kuaishou)는 ChatGLM 텍스트 인코더가 필요해 Forge에서 쓸 수 없어 제외.

## Forge 쪽 고친 것 (PC, 2026-11-27)

- `webui-user.bat`의 `--ckpt-dir C:\livay-models\sd`가 인자 파싱에서 역슬래시가 빠져 모델을 못 찾았다. 11-26부터 Forge가 내려받은 realisticVision(SD1.5)으로만 그렸다. `C:/livay-models/sd`로 고침.
- Forge(2024-08판)는 API의 `override_settings`를 적용하지 않아 화풍별 체크포인트가 바뀌지 않았다. `modules/processing.py`의 `process_images`가 그리는 동안만 적용하고 되돌리게, `modules/sd_models.py`의 `forge_model_reload`가 불러올 모델을 다시 정하게 패치했다(원본 `*.bak-20261127`). 체크포인트를 바꿀 때 20~90초 더 걸린다.

## 자체 모델용 프롬프트 (2026-11-27)

표지·장면 프롬프트 지시문은 참조 이미지를 쓰는 모델(FLUX Kontext·Imagen) 기준이라, 자체 모델(SDXL txt2img)에서는 인물이 "reference image #1"로만 적혀 외모가 빠지거나 "Place the character from the first image" 같은 문장이 붙었다. 여러 인물을 넣으면 SDXL이 외모를 섞어 한 사람으로 그렸다.

- 자체 모델은 **1인만 그린다**. 표지·장면 모두 맨 앞 인물 한 명만 넘기고, 배경이 아니면 1인 태그(solo)를 붙인다.
- 장면은 1인 SDXL 전용 지시문(`_SYS_SCENE_SDXL`)으로 만든다. 다른 인물은 언급하지 않고, 외모를 직접 쓴다. 애니는 Danbooru 태그로 쓴다.
- 표지는 참조 번호 없이 외모를 직접 쓰도록 지시를 덧붙인다(`_sdxl_clause`).
- 원래 공급자로 그릴 때는 바뀌지 않는다.
