# ③ media-api 분리 검토 v1.0

> **판정 요약:** 분리 기준 네 가지에 **전부 걸린다**. 그런데 **지금 마운팅만 나누면
> 무거운 것이 안 따라온다** — 영상 생성이 media 라우트로 들어오지 않고 game 라우트로
> 들어오기 때문이다. 그래서 단계를 나눈다: 라우트 이전(A)은 지금 해도 되고,
> 의존성을 떼는 것(B)은 위임 전환이 먼저이며, **영상은 media-api가 아니라 ④ 워커로
> 가는 것이 맞다**(C).

기준일 2026-08. 근거는 전부 코드와 실측이다.

---

## 1. 분리 기준 4가지 (분산 체제 v1.0 §5) 적용

universe를 나눌 때 쓴 것과 같은 기준이다(`app/entrypoints/universe_api.py` 서문).

| 기준 | media | 근거 |
|---|:---:|---|
| ① 스케일 프로파일 | **✓** | 이미지 생성 수 초~수십 초, ffmpeg 인코딩 **1.7 vCPU-초 / 211MB**(실측). 같은 인스턴스의 나머지는 ms급이다. |
| ② 배포 주기 | **✓** | 프로바이더가 7종(replicate·fal·seedance·veo·kling·runway·pika)이고 교체가 잦다. 지금은 그 한 줄 바꾸자고 **결제가 도는 app-api를 다시 배포**한다. |
| ③ 의존성 무게 | **✓✓** | `requirements/media.txt` 18줄(aiplatform·genai·replicate·Pillow·soundfile·imageio-ffmpeg)이 app-api 이미지에 통째로 들어간다. base는 36줄이다. |
| ④ 장애 격리 | **✓** | `512Mi / CPU=1 / CONCURRENCY=80`. 인코딩 하나가 211MB이므로 **동시 두 건이면 OOM**이고, 그때 같은 인스턴스의 인플라이트 80건(결제 포함)이 함께 죽는다. |

**넷 다 걸린다.** universe는 같은 기준으로 이미 나눴다.

## 2. 그런데 media는 leaf가 아니다

`.importlinter` 계약 1의 동결 목록이 이미 이걸 적어 두고 있다.

**밖에서 media를 in-process로 부르는 곳 — 4군데:**

| 부르는 쪽 | 무엇을 |
|---|---|
| `content/routes/content.py` | `ImageGenService` |
| `game/routes/game.py` | `ImageGenService`, **`VideoGenService`** |
| `game/services/party_service.py` | `ImageGenService` |
| `studio/services/node_asset_service.py` | `ImageGenService` (Phase 1 한시 승인 — "media-api 분리 시 위임 전환") |

**media가 도로 game을 부르는 곳 — 2군데** (함수 안 import로 순환을 피해 둔 자리다):

- `media/services/video_gen_service.py` → `game.services.game_service`
  (`_compute_tts_configs` — **private 메서드를 도메인 밖에서 부른다**)
- `media/services/image_gen_service.py` → `game.services.party_service._display_scene_col`

여기에 `app.utils.scene → game.party_service`(공용 유틸이 도메인을 역참조하는 기존 부채)가
간접 체인으로 붙어 있다.

**결론:** 네트워크 경계를 넣으려면 이 6개를 먼저 정리해야 한다. 정리 전에는 media를
따로 배포해도 **같은 이미지**를 쓸 수밖에 없고, 그러면 ③ 의존성 무게의 이득이 0이다.

## 3. 결정적 사실 — 무거운 것은 media 라우트로 안 들어온다

media 라우트 전체:

```
image:  /styles  /generate/character  /generate/character/closeup
media:  /library  /content/{id}/cover  /content/{id}/character/{cid}
        /{media_id}/apply  /clear  DELETE /{media_id}
audio:  /tts  /catalog  /bgm/prompt/theme  /bgm/prompt/character  /bgm/generate
```

**영상 엔드포인트가 없다.** 영상 생성은 `game/routes/game.py`가 `VideoGenService`를
직접 들고 돈다. 즉 **라우트만 옮기는 분리로는 211MB 인코딩이 app-api에 그대로 남는다** —
이번 검토를 부른 문제가 해결되지 않는다.

또 하나: `_call_pika`의 폴링이 최대 30회 × 10초 = **300초**인데 app-api 요청 타임아웃은
**100초**다(`deploy.sh`). 영상은 지금도 HTTP 요청 수명에 안 맞는다.

## 4. 그래서 영상은 media-api가 아니다

A2A 검토서(§3)가 이미 같은 판정을 내려 뒀다 — ③ media-api는 "**현재는 동기 생성 위주**"라
△였고, 장기 작업의 정규 위치는 **④ export-workers(Cloud Run Jobs)**다.

영상 생성은 프로바이더 폴링 수 분 + 인코딩이다. 요청 수명에 묶인 서비스로 옮기면
media-api가 app-api의 타임아웃 문제를 그대로 물려받는다. **옮길 곳은 워커다.**

## 5. 단계안

**A. 라우트 이전 (지금 가능, 작다)**
`app/entrypoints/media_api.py` + `Dockerfile.media`(base+media) + `deploy-media.sh`.
image·audio·media 라우트를 옮기고 인스턴스를 인코딩에 맞게 잡는다(메모리 ≥1Gi,
CONCURRENCY 낮게). 얻는 것: ①②④ — 이미지/TTS/BGM 생성이 결제 경로와 인스턴스를
나눠 쓰지 않는다. **못 얻는 것: ③** — 4개 in-process 호출 때문에 이미지를 못 줄인다.
클라이언트는 baseUrl이 하나 더 는다(universe에서 이미 한 선택).

**B. 위임 전환 (③을 얻으려면 필수)**
4개 호출부를 HTTP 위임으로 바꾸고, media→game 역참조 2개를 끊는다.
`_compute_tts_configs`가 game의 private이라 **경계를 그으려면 이 계산이 어디 것인지부터
정해야 한다** — 대사·목소리 설정은 game 것이고 합성은 media 것이라, TTS 설정을 요청에
실어 보내는 쪽이 맞다. 끝나면 app-api가 `requirements/media.txt` 18줄을 통째로 던다.

**C. 영상 → ④ 워커**
media-api가 아니라 Jobs로 뺀다. 그때 다운로드 시점 표식(§11 권고)도 같은 자리에서 굽는다.

## 6. 지금 판단

**A는 이번 문제(인코딩 메모리)를 못 푼다.** 그건 C의 몫이다. A를 먼저 하는 이유는
따로 있다 — 프로바이더 교체가 결제 서비스 재배포를 부르는 것(②)과, 이미지 생성이
결제와 같은 인스턴스에서 OOM을 낼 수 있는 것(④).

**순서 권고: C → A → B.** 가장 무겁고 가장 안 맞는 것(영상)이 먼저 나가야 나머지
판단이 쉬워진다. A를 먼저 하면 영상이 남은 app-api와, 영상이 없는 media-api를 둘 다
인코딩용으로 키워 두는 상태가 된다.

**아직 결정 안 된 것:** ④ export-workers는 C9로 유예 중이다. 그게 서기 전에는 C를
시작할 수 없고, 그러면 A만 단독으로 할지(②④만 얻고 ③은 나중) 다시 판단해야 한다.

---

## 7. 부록 — 잡을 접은 비용 근거 (2026-08)

**단가는 이 환경에서 확인하지 못했다**(외부 HTTPS 차단). 아래 두 값은 기억에 기댄
것이라 **운영 전에 실제 가격표로 확인해야 한다.** 다만 결론은 단가가 아니라 **배수**에
있어서, 단가가 몇 배 틀려도 판단은 뒤집히지 않는다.

가정: `$0.000024/vCPU-초`, `$0.0000025/GiB-초`, 환율 1500원. 무료 등급 미반영.

**잡 + 1분 스케줄이었다면 — 일이 없어도 나가는 돈**

한 달 43,200회 실행한다. 각 실행은 컨테이너를 띄우고 Firebase를 초기화하고 문서를
훑고 끝난다. 2 vCPU / 2GiB 기준:

| 실행당 시간 | 월 비용 |
|---|---|
| 3초 | 약 **$6.9** (1만 원) |
| 5초 | 약 **$11.5** (1.7만 원) |
| 10초 | 약 **$22.9** (3.4만 원) |

**실제 굽는 비용 — 방식과 무관하게 같다**

건당 1.7 vCPU-초 / 최대 211MB(실측):

| 월 표식 건수 | 비용 |
|---|---|
| 100 | 약 6원 |
| 1,000 | 약 **63원** |
| 10,000 | 약 625원 |

**즉 월 1,000건을 굽는 데 63원인데, 그 일을 미루려고 빈 큐를 훑는 데 1.7만 원을
쓰게 된다 — 270배다.** 무료 등급도 이 구도를 못 바꾼다: 인코딩(1,700 vCPU-초)은
무료 한도 안에 넉넉히 들어가지만, 폴링(432,000)은 한참 넘긴다.

**media-api는 `min-instances=0`이라 유휴 비용이 없다.** 대가는 콜드 스타트 —
한동안 아무도 안 받아 가면 첫 다운로드가 인스턴스 기동을 기다린다. 30초 스케줄
대기보다는 짧지만 0은 아니다.

**접수 때 잡을 실행하는 변형**(스케줄 없이)은 유휴 비용이 없어진다. 그래도 다운로드
때마다 잡 시작 비용을 물고, `google-cloud-run` 의존성과 실행 권한이 는다 — 요청 안에서
1.7초에 끝나는 일에 그 값을 치를 이유가 없다.

**참고로 app-api는 `min-instances=1`이라 상주 비용이 있다** — 512Mi·CPU 1로 한 달
상주하면 위 단가 기준 $65 남짓이다(유휴 CPU 할인 미반영이라 상한). 잡의 폴링 비용을
"작다"고 볼지 판단할 때 이 숫자가 기준선이 된다.

**정책으로 굳혔다**(총괄 확정 2026-08 — 유휴 비용 0): **모든 배포 단위가
`min-instances=0`이다.** app-api도 포함이라 `1`에서 내렸다 — 위 단가 기준 상주 비용
$65 남짓이 사라지고, 대가로 한동안 조용하다가 오는 첫 요청이 콜드 스타트를 문다.
개시 후 실트래픽이 붙으면 다시 볼 자리다(`tests/test_idle_cost.py`부터 고치게 된다).
값이 **세 곳**(`deploy.sh`·`deploy-e2.sh`·`cloudbuild.yaml`)에 있어서 한 곳만 고치면
다음 CI 배포가 조용히 되돌린다 — 그래서 검사로 묶었다.

**④ export-workers를 세울 때도 같다.** 스케줄 폴링으로 상주시키지 않고 **필요할 때
실행**한다. 잡의 존재 이유는 오래 걸리는 일을 요청 밖으로 빼는 것이지 대기 인스턴스를
두는 것이 아니다.
