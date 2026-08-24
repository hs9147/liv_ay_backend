# ③ media-api 분리 검토 v1.0

> **판정 요약:** 분리 기준 네 가지에 **전부 걸린다**. 그런데 **마운팅만 나누면
> 무거운 것이 안 따라온다** — 영상 *생성*이 media 라우트가 아니라 game 라우트로
> 들어오기 때문이다. 그래서 단계를 나눴다: 라우트 이전(A), 위임 전환(B), 영상(C).
>
> **결과(2026-08 배포 완료):** A를 했고 ③ media-api가 섰다. C는 **워커가 아니라
> media-api에서 동기로** 끝났다 — §4의 "④ 워커로 간다"는 판단을 §7의 실측이
> 뒤집었다(잡의 폴링 비용이 굽는 값의 수백 배, 대기는 30초 대 1.7초). B는 그대로
> 남아 있고, 그래서 ③ 의존성 무게는 아직 못 얻었다.

기준일 2026-08. 근거는 전부 코드와 실측이다. **§4~6은 당시 판단 기록이고, 결론은
§7이 대체했다** — 뒤집힌 과정을 지우지 않고 남긴다.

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

**media가 도로 game을 부르는 곳 — 2군데였고, 2026-08에 둘 다 끊었다.**

- `video_gen_service` → `game_service._compute_tts_configs`
  **해결:** 계산하지 않고 읽는다. game이 씬을 만들 때 이미 `display_scene.tts_configs`로
  얹어 저장하므로 같은 값을 들고 있었다. 남의 private을 건너와 부를 이유가 없었다.
- `image_gen_service` → `party_service._display_scene_col`
  **해결:** 포트로 뒤집었다(`app/shared/multi_display_scene.py`). 저장 위치는 game의
  것이고, game이 자기를 등록한다 — `content_publishing`과 같은 모양이다.

`.importlinter` 동결 목록에서 두 줄이 빠졌고 계약은 그대로 지켜진다.
남은 것은 `app.utils.scene → game.party_service`(공용 유틸이 도메인을 역참조하는 기존
부채)뿐이다. 이건 이번 변경과 무관한 자리라 손대지 않았다.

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

## 4. 그래서 영상은 media-api가 아니다 *(뒤집힘 — §7 참조)*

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

**C. 영상 → ④ 워커** *(뒤집힘)*
당시 판단은 Jobs였다. 실제로는 **media-api에서 요청 안에 굽는 것으로 끝났다** — 표식
인코딩이 1.7초라 요청 수명 안에 들고, 잡의 폴링이 굽는 값보다 수백 배 비쌌다(§7).
영상 *생성*(프로바이더 폴링 최대 300초)은 여전히 요청 수명을 넘고 app-api에 남아 있다 —
그건 B가 끝나야 옮길 수 있다.

## 6. 지금 판단

**A는 이번 문제(인코딩 메모리)를 못 푼다.** 그건 C의 몫이다. A를 먼저 하는 이유는
따로 있다 — 프로바이더 교체가 결제 서비스 재배포를 부르는 것(②)과, 이미지 생성이
결제와 같은 인스턴스에서 OOM을 낼 수 있는 것(④).

**당시 권고는 C → A → B였다.** 실제로는 **A와 (형태가 바뀐) C가 함께** 갔다 — 표식
굽기가 잡을 필요로 하지 않는다는 것이 드러나면서 C가 A 안으로 들어왔기 때문이다.
④ export-workers는 여전히 서지 않았고(C9), **세울 이유도 아직 없다.**

**남은 것은 B다.** in-process 호출 4개와 역참조 2개를 위임으로 바꿔야 app-api가
`requirements/media.txt` 18줄을 던다. 영상 *생성*을 media-api로 옮기는 것도 여기 걸린다 —
지금은 `game/routes/game.py`가 `VideoGenService`를 직접 들고 있다.

---

## 8. B단계 진행 (2026-08)

역참조 2개는 끊었다(`app/shared/multi_display_scene.py`, TTS 설정을 씬에서 읽기).
in-process 호출 4개는 **세 가지 서로 다른 방법으로** 풀린다 — 하나로 안 되는 이유가
있어서다.

| 호출부 | 실제 성격 | 처리 | 상태 |
|---|---|---|---|
| `game/routes/game.py` × 2 | 라우트가 media 일을 하고 있었다 | media로 이전(경로 유지) | 끝 |
| `content/routes/content.py` | 〃 | 〃 | 끝 |
| `party_service` 풀 **조회** | media가 아니라 캐시였다 | `app/shared`로 승격 | 끝 |
| `party_service` 풀 **굽기** | 진짜 생성 | HTTP 위임 | 코드 완료·설정 대기 |
| `node_asset_service` 저장 | media가 아니라 스토리지였다 | `app/shared`로 승격 | 끝 |
| `node_asset_service` 생성 | 진짜 생성 | HTTP 위임 | 코드 완료·설정 대기 |

**갈라 본 것이 요점이다.** 넷 다 "media 호출"로 보였지만, 위임이 실제로 필요한 것은
둘뿐이었다 — 나머지는 잘못된 자리에 있던 라우트 셋, media로 잘못 분류돼 있던 캐시
하나, 그리고 AI가 한 줄도 없는 스토리지 헬퍼 하나다. 마지막 것은
`ImageGenService`의 private 메서드로 있어서, 그림을 저장하고 싶은 쪽은 전부 media
서비스를 통째로 들고 와 밑줄 붙은 메서드를 건너와 불러야 했다.

**호출 두 가지가 서로 다르다는 것도 갈라야 했다.** 스튜디오 에셋은 사용자가 결과를
기다리고 보석이 걸려 있어서 **실패가 예외로 올라와야** 환불이 돈다. 배경 풀 굽기는
응답을 이미 보낸 뒤라 예외를 받을 사람이 없어서 **로그가 유일한 흔적이다.** 하나로
합치면 둘 중 하나가 조용해진다 — `call_internal` / `call_internal_quietly`.

**위임 방식** — `app/core/internal_auth.py`. Cloud Run 메타데이터 서버가 발급하는
OIDC 토큰으로 서비스가 서비스를 부른다. 키 파일 없음(총괄 확정: ADC만). media-api는
앱이 직접 부르는 서비스라 `--allow-unauthenticated`로 떠 있어서 IAM이 대신 막아
주지 않는다 — 내부 엔드포인트가 토큰을 스스로 검증하고, 이메일이 우리 서비스
계정인지까지 본다. `INTERNAL_CALLER_SA_NAME`이 비면 전부 거절한다(fail-closed).

**`MEDIA_API_URL`이 스위치다.** 비어 있으면 예전처럼 app-api가 직접 굽는다 —
media-api를 띄우기 전에도, 로컬에서도 안 깨진다. 채우면 위임이 시작된다.
**이 값이 채워지고 `node_asset_service`까지 끝나야** `requirements/media.txt`가
app-api 이미지에서 빠진다. 하나라도 남으면 import가 남고 의존성도 남는다.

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
값이 **두 곳**(`deploy.sh`·`cloudbuild.yaml`)에 있어서 한 곳만 고치면 다음 CI 배포가
조용히 되돌린다 — 그래서 검사로 묶었다. (`deploy-e2.sh`는 2026-08 폐기.)

**④ export-workers를 세울 때도 같다.** 스케줄 폴링으로 상주시키지 않고 **필요할 때
실행**한다. 잡의 존재 이유는 오래 걸리는 일을 요청 밖으로 빼는 것이지 대기 인스턴스를
두는 것이 아니다.
