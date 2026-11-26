# 자체 모델 그림 체크포인트 검토 (2026-11-27)

자체 모델(어드민 전용) 그림은 집 PC의 SD WebUI Forge(`https://ai.cho-fam.com/sd`)가 그린다. 체크포인트는 PC의 `C:\livay-models\sd`에 두고, 화풍별 칸은 `env.production.yaml`의 `SELF_IMAGE_CHECKPOINT*`로 정한다. 같은 장면(노에·하루·예린 셀카)을 모델마다 그려 비교했다.

## 칸 배치

| 칸 | 체크포인트 | 이유 |
|---|---|---|
| 애니 (`SELF_IMAGE_CHECKPOINT`) | animagine-xl-4.0-opt | 그대로 |
| 실사 (`SELF_IMAGE_CHECKPOINT_REALISTIC`) | 후보군: DreamShaperXL_Turbo_v2_1, leosamsHelloworldXL_helloworldXL70, zavychromaxl_v80 | 후보군으로 운영(쉼표로 적고 요청마다 하나를 무작위로). DreamShaper는 세미리얼 칸에서 실사로 나와 옮겨 옴. majicMIX는 SD1.5라 크기·설정이 달라 뺌 |
| 세미리얼 (`SELF_IMAGE_CHECKPOINT_SEMI_REALISTIC`) | realcartoonXL_v6 (확정) | 매끈하고 살짝 그림 같은 2.5D로 실사·애니 사이에 가장 맞음 |

터보 체크포인트(이름에 `turbo`)는 어느 칸에 있든 8단계·CFG 2·DPM++ SDE Karras로 그린다(`_self_image_profile`).

## 모델별 결과

| 모델 | 형식 | 결과 | 결정 |
|---|---|---|---|
| Animagine XL 4.0 | SDXL | 캐릭터 설정을 잘 따름. 체형을 따로 막지 않으면 몸매가 강조됨 | 애니 칸 |
| DreamShaper XL Turbo v2.1 | SDXL 터보 | CFG가 낮아 부정 프롬프트가 약하고 결과가 실사에 가까움 | 실사 칸 |
| RealVisXL V5.0 | SDXL | 피부 결을 거칠게 그려 동양인 인물이 실제보다 나이 들어 보임. 실사는 DreamShaper, 동양인 실사는 LEOSAM이 맡아 남는 용도가 없음 | **삭제** |
| LEOSAM HelloWorld XL 7.0 (중국 작가) | SDXL | 동양인 얼굴이 가장 자연스럽고 깔끔함 | 실사 후보군 |
| majicMIX realistic v7 (중국 작가) | SD1.5 | 동양인 얼굴은 좋으나 어려 보이고, 512×768이라 해상도가 낮고 옷 지시를 덜 따름 | 보관(검토) |
| ZavyChroma XL v8 | SDXL | 세미리얼로 지시해도 다듬은 실사에 가까움 | 실사 후보군 |
| RealCartoon XL v6 | SDXL | 매끈한 2.5D, 실사와 애니 사이 | 세미리얼 칸 |

받은 곳: LEOSAM `misri/leosamsHelloworldXL_helloworldXL70`, majicMIX `digiplay/majicMIX_realistic_v7`, ZavyChroma `misri/zavychromaxl_v80`, RealCartoon `jzli/realcartoonXL-v6`(모두 Hugging Face 재업로드, 원본 Civitai). 라이선스는 원본 Civitai 페이지 조건을 따른다. 상업 이용 전에 원본 조건을 다시 확인한다.

XXMix_9realistic SDXL(중국 작가)은 diffusers 형식만 있어 Forge에 바로 넣을 수 없어 제외. Kolors(Kuaishou)는 ChatGLM 텍스트 인코더가 필요해 Forge에서 쓸 수 없어 제외.

## Forge 쪽 고친 것 (PC, 2026-11-27)

- `webui-user.bat`의 `--ckpt-dir C:\livay-models\sd`가 인자 파싱에서 역슬래시가 빠져 모델을 못 찾았다. 11-26부터 Forge가 내려받은 realisticVision(SD1.5)으로만 그렸다. `C:/livay-models/sd`로 고침.
- Forge(2024-08판)는 API의 `override_settings`를 적용하지 않아 화풍별 체크포인트가 바뀌지 않았다. `modules/processing.py`의 `process_images`가 그리는 동안만 적용하고 되돌리게, `modules/sd_models.py`의 `forge_model_reload`가 불러올 모델을 다시 정하게 패치했다(원본 `*.bak-20261127`). 체크포인트를 바꿀 때 20~90초 더 걸린다.
