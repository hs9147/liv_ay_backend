# 자체 모델 그림 체크포인트 검토 (2026-11-27)

자체 모델(어드민 전용) 그림은 집 PC의 SD WebUI Forge(`https://ai.cho-fam.com/sd`)가 그린다. 체크포인트는 PC의 `C:\livay-models\sd`에 두고, 화풍별 칸은 `env.production.yaml`의 `SELF_IMAGE_CHECKPOINT*`로 정한다. 같은 장면(노에·하루·예린 셀카)을 모델마다 그려 비교했다.

## 칸 배치

| 칸 | 체크포인트 | 이유 |
|---|---|---|
| 애니 (`SELF_IMAGE_CHECKPOINT`) | animagine-xl-4.0-opt | 그대로 |
| 실사 (`SELF_IMAGE_CHECKPOINT_REALISTIC`) | 후보군(선호순): zavychromaxl_v80, leosamsHelloworldXL_helloworldXL70, DreamShaperXL_Turbo_v2_1 | 후보군으로 운영(쉼표로 적고, 아래 장부에서 그 그림 종류를 잘한다고 적힌 후보로 그림). DreamShaper는 세미리얼 칸에서 실사로 나와 옮겨 옴. majicMIX는 SD1.5라 크기·설정이 달라 뺌(이후 삭제) |
| 세미리얼 (`SELF_IMAGE_CHECKPOINT_SEMI_REALISTIC`) | realcartoonXL_v6 (확정) | 매끈하고 살짝 그림 같은 2.5D로 실사·애니 사이에 가장 맞음 |
| 리얼애니 (`SELF_IMAGE_CHECKPOINT_REAL_ANIME`, 화풍 id `real_anime`) | 후보군(선호순): yomama25DIllustrious_illustriousV20, RaemuXLv3, WillowbarkXL_V1 | 애니+실사 혼합 2.5D 화풍을 새로 둠(2026-11-27). 애니 기반 병합이라 태그 프롬프트, DPM++ 2M Karras·CFG 6·28단계. 실사처럼 장부로 고름. 일반 사용자 화풍 목록에도 있다(2026-11-27): 평소 공급자(Vertex·fal)는 화풍을 프롬프트 문구 "2.5D art blending anime and realism."로 받고, Replicate는 세미리얼 모델로 그림 |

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
| CyberRealistic XL Play v10 | SDXL | 피부 결이 거칠고 하루가 나이 들어 보임. 실사는 ZavyChroma·LEOSAM, 동양인 실사는 Asian Realism이 맡아 남는 용도가 없음 | **삭제** |

## 대기 후보 (2026-11-27, 내부 성인 테스트용 검토)

동양인 묘사와 내부 성인 기능 테스트(상업 이용 아님)를 보려고 받아 PC에 두었다. 기본 칸에는 넣지 않고, 성인 모델 후보(`SELF_IMAGE_CHECKPOINT_ADULT*`)로 둔다(아래 '어드민 모델 고르기'). 같은 장면(노에 연구실·하루 새벽 호텔 침대·예린 교실)으로 비교했다.

| 후보 | 계열 | 결과 | 라이선스 |
|---|---|---|---|
| Asian Realism by Stable v2.0 | 실사 | 동양인 얼굴이 가장 자연스러움. 하루에게 동물 귀를 붙이는 등 애니 흔적이 섞임 | stable-yogi-community |
| NoobAI-XL v1.1 | 애니 | 그림 완성도가 가장 높음. 부정 프롬프트로 막아도 체형이 강조됨 | FAIPL-1.0-SD |
| WAI-NSFW-illustrious v14 | 애니 | 선이 깨끗하고 세 사람 모두 설정을 잘 따름 | FAIPL-1.0-SD |
| WAI-REAL_CN v11 | 세미리얼 | 혼혈 표현("Japanese-French", "half-Korean half-Russian")이 있으면 노에가 나이 든 서양 인상으로 나옴. 혼혈 표현을 빼면 동양인 얼굴이 가장 사진에 가까움. 예린(29세)을 10대처럼 그림 | 저장소에 표기 없음 |
| WAI-REALMIX v11 | 세미리얼 | 예린을 학교 문양 니트·짧은 치마에 어린 얼굴로 그림. 혼혈 표현을 빼면 노에가 동양인 얼굴이 되나 성숙해 보임 | 저장소에 표기 없음 |

WAI 세미리얼 두 후보는 성인 설정 인물도 어리게 그리는 경향이 있어, 성인 테스트에 쓰려면 나이 표현을 보강해야 한다. 혼혈 표현이 서양 인상을 끌어오는 현상은 운영 프롬프트(캐릭터 외모 문장을 그대로 씀)에서도 생길 수 있다.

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

## 세미리얼 혼합(애니+실사) 후보 (2026-11-27)

국적 표현 없이 인상착의로만 같은 장면(노에 연구실·하루 새벽 호텔 침대·예린 교실)을 그렸다. 세 후보 모두 리얼애니 칸 후보군으로 운영한다(위 칸 배치).

| 후보 | 섞은 것 | 결과 | 라이선스 |
|---|---|---|---|
| RaemuXL v3 (`Raelina/RaemuXL`) | Animagine 3.1 + RealCartoon XL v6 | 빛 번짐·파티클 같은 효과가 과하고 노에가 서양 인상. 예린은 성인 얼굴로 무난 | FAIPL-1.0-SD |
| WillowbarkXL V1 (`HomeOfBarks/Willowbark`) | Animagine 3 기반 2.5D 병합 | 회화풍 2.5D. 노에·하루가 서양 인상이고 하루가 나이 들어 보임. 예린은 좋음 | FAIPL-1.0-SD |
| yomama 2.5D Illustrious v2 (`LyliaEngine/yomama25DIllustrious_illustriousV20`) | Illustrious 계열 애니+실사 | 셋 중 가장 깔끔한 2.5D. 세 사람 모두 설정을 따르고 성인 얼굴 | CDLA-Permissive-2.0 |
| RealCartoon XL v6 (현재 칸) | — | 국적 표현을 빼자 노에·하루가 서양 인상, 예린이 남아시아 인상으로 바뀜 | — |

국적 표현을 빼면 모델이 동양인 얼굴을 기본으로 그리지 않는다. 인상착의(눈매·얼굴형·코·피부톤)를 더 구체적으로 써야 한다.

## 어드민 모델 고르기 (2026-11-27)

앱의 어드민 '자체 모델 사용' 칸에서 화풍(애니·리얼·세미리얼)마다 그릴 체크포인트를 고른다. 고르지 않으면 칸 기본(위 칸 배치)으로 그린다.

- 앱은 고른 것을 기기에 저장하고 `X-Livay-Self-Image-Model: anime=<이름>;realistic=<이름>` 헤더로 싣는다. 서버는 어드민이 자체 모델을 켠 요청에서만 따른다.
- 고를 수 있는 것: 그 화풍 칸의 후보. **NSFW 필터를 해제한 어드민**(성인 인증 + NSFW 켬)이면 성인 모델 후보까지.
  - 애니 `SELF_IMAGE_CHECKPOINT_ADULT`: waiNSFWIllustrious_v140, NoobAI-XL-v1.1
  - 실사 `SELF_IMAGE_CHECKPOINT_ADULT_REALISTIC`: asianRealismByStable_v20FP16
  - 세미리얼 `SELF_IMAGE_CHECKPOINT_ADULT_SEMI_REALISTIC`: waiREALCN_v110, waiREALMIX_v11
- 목록에 없는 이름(성인 허용이 풀린 뒤의 성인 모델 등)은 무시하고 칸 기본으로 그린다.
- 성인 모델로 그릴 때는 어려 보이는 외형을 막는 부정어(`SDXL_ADULT_MODEL_NEG`: child, loli, shota, underage, young-looking, teenager, school uniform)를 늘 붙인다. 끌 수 없다.
- 고른 모델은 그 화풍의 샘플링·품질 태그로 그린다(실사 칸 장부 고르기는 건너뜀).

## 국적 표현 (2026-11-27, 모델별)

- **혼혈·복합 국적·혈통 문구는 늘 쓰지 않는다**(half-Korean half-Russian, Japanese-French, mixed heritage, descent). 얼굴을 서양 인상·엉뚱한 나이로 끌고 갔다.
- **국적 한 단어는 체크포인트마다 다르다.** 장부(`SELF_IMAGE_LEDGER`)에 `nationality: True`인 체크포인트는 남기고(복합 국적은 첫 국적 하나로), 적지 않은 체크포인트는 지우고 인상착의로만 그린다.
- 지시문(`_SDXL_NO_NATIONALITY`)은 혼혈 문구를 금지하고 국적은 한 단어까지만 쓰게 하며, 그리기 직전 `strip_nationality(keep_single=...)`가 장부대로 맞춘다. 자체 모델 장면 머리말에서는 국적어를 뺐다(`_STYLE_NAMES_SDXL`). french braid·japanese clothes 같은 옷·머리 이름은 남긴다.

| 남김 (`nationality: True`) | 근거 |
|---|---|
| RaemuXLv3, WillowbarkXL_V1 | 국적어가 없으면 서양 인상(Willowbark는 나이 들어 보임), 넣으면 동양인 성인 얼굴 |
| realcartoonXL_v6, waiREALCN_v110, waiREALMIX_v11 | 국적어가 없으면 서양·남아시아 인상, 한 단어를 넣으면 동양인 얼굴 |

그 밖(애니 animagine·NoobAI·WAI-NSFW, 실사 zavychroma·leosam·dreamshaper·asianRealism, 리얼애니 yomama)은 지운다. yomama는 넣어도 차이가 작았고, 나머지는 아직 비교하지 않았다. 비교하면 장부와 이 표를 함께 고친다.
