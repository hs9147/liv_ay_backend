from pydantic import BaseModel
from typing import Optional
from datetime import datetime
from enum import Enum


class TransactionType(str, Enum):
    # 수입
    DAILY_COIN = "daily_coin"                  # 매일 50코인
    AD_WATCH = "ad_watch"                      # 광고 시청 20코인
    PLAY_MISSION = "play_mission"              # 일일 플레이 미션 10코인
    TUTORIAL_MISSION = "tutorial_mission"      # 튜토리얼(첫 사용) 미션 보상
    PHONE_VERIFY_REWARD = "phone_verify"       # 전화번호 인증 50코인
    FIRST_CONTENT_REWARD = "first_content"     # 첫 콘텐츠 게시 100코인
    VIRAL_CONTENT_REWARD = "viral_content"     # 흥행 기대치 90점+ 200코인
    CREATOR_REVENUE = "creator_revenue"        # 크리에이터 수익 정산
    CASHOUT_REFUND = "cashout_refund"          # 현금화 지급(토스) 실패 시 캐시 환불
    PURCHASE_GEM = "purchase_gem"              # 보석 구매
    GEM_TO_COIN = "gem_to_coin"               # 보석→코인 교환 (1보석=50코인)
    PRO_MONTHLY_GEM = "pro_monthly_gem"        # 프로 월정액 보석 60개
    CASH_PURCHASE_GEM = "cash_purchase_gem"    # 캐시로 보석 구매
    CASH_PURCHASE_COIN = "cash_purchase_coin"  # 캐시로 코인 구매
    ADMIN_GRANT = "admin_grant"                # 관리자 일괄 지급 (보석/코인)

    # 지출
    IMAGE_GEN = "image_gen"                    # 캐릭터 이미지 생성 1보석
    TEXT = "text"                              # 텍스트 입력 2코인
    HINT = "hint"                              # 선택지 힌트 2코인
    CUSTOM_TEXT = "custom_text"                # 임의 텍스트 입력 10코인
    IMAGE_GEN_REFUND = "image_gen_refund"      # 캐릭터 이미지 생성 실패 환불
    BGM_GEN = "bgm_gen"                        # BGM 생성 2보석
    BGM_GEN_REFUND = "bgm_gen_refund"          # BGM 생성 실패 환불
    CHARACTER_CLOSEUP_GEN = "character_closeup_gen"               # 캐릭터 클로즈업 이미지 생성 1보석
    CHARACTER_CLOSEUP_GEN_REFUND = "character_closeup_gen_refund"  # 클로즈업 생성 실패 환불
    TEXT_REFUND = "text_refund"                # 텍스트 입력 실패 시 코인 환불
    CUSTOM_TEXT_REFUND = "custom_text_refund"  # 장면 생성 실패 시 코인 환불
    HINT_REFUND = "hint_refund"                # 힌트 생성 실패 시 코인 환불
    SCENE_IMAGE_GEN = "scene_image_gen"        # 장면 이미지 생성 2보석
    SCENE_IMAGE_GEN_REFUND = "scene_image_gen_refund"  # 장면 이미지 생성 실패 환불
    STUDIO_ASSET_GEN = "studio_asset_gen"              # Studio 에셋 이미지 생성 (C10: AI 생성=보석)
    STUDIO_ASSET_GEN_REFUND = "studio_asset_gen_refund"  # Studio 에셋 생성 실패 환불
    STUDIO_TRANSLATE = "studio_translate"              # Studio 번역 초벌 생성 (locale당 2보석)
    STUDIO_TRANSLATE_REFUND = "studio_translate_refund"  # Studio 번역 실패 환불
    SCENE_VIDEO_GEN = "scene_video_gen"        # 장면 동영상 생성 10보석
    SCENE_VIDEO_GEN_REFUND = "scene_video_gen_refund"  # 장면 동영상 생성 실패 환불
    COVER_GEN = "cover_gen"                       # 표지 이미지 생성 1보석
    COVER_GEN_REFUND = "cover_gen_refund"         # 표지 이미지 생성 실패 환불
    CONTENT_REGISTER = "content_register"          # 5000자 이상 작품 등록 1보석
    CONTENT_REGISTER_REFUND = "content_register_refund"  # 작품 등록 실패 환불
    CONTENT_EXTRACT_STREAM = "content_extract_stream"           # v2.5 씬 기반 구조 추출 2보석
    CONTENT_EXTRACT_STREAM_REFUND = "content_extract_stream_refund"  # 추출 실패 환불
    EPISODE_GENERATE = "episode_generate"                           # 에피소드 생성 1보석
    EPISODE_GENERATE_REFUND = "episode_generate_refund"             # 에피소드 생성 실패 환불
    WHATIF_EVENTS = "whatif_events"                                 # What if 사건 재구성 1보석
    WHATIF_EVENTS_REFUND = "whatif_events_refund"                   # What if 사건 재구성 실패 환불
    WHATIF_STORY = "whatif_story"                                   # What if 스토리 재작성 2보석
    WHATIF_STORY_REFUND = "whatif_story_refund"                     # What if 스토리 재작성 실패 환불
    SEQUEL_WRITE = "sequel_write"                                   # 속편 작성 2보석
    SEQUEL_WRITE_REFUND = "sequel_write_refund"                     # 속편 작성 실패 환불
    CUSTOM_NAME = "custom_name"                                     # 싱글 게임 시작 시 이름 직접 입력 1보석
    CUSTOM_NAME_REFUND = "custom_name_refund"                       # 이름 직접 입력 처리 실패 환불
    ITEM_PURCHASE = "item_purchase"               # 상점 커스텀 아이템 구매 (보석)
    TTS = "tts"                                   # TTS 음성 합성 10자당 2코인 (캐시 히트 시 제외)
    TTS_REFUND = "tts_refund"                     # TTS 합성 실패 시 코인 환불
    PURCHASE_REFUND = "purchase_refund"           # 청약철회로 환불한 만큼 보석 회수


class CurrencyType(str, Enum):
    COIN = "coin"
    GEM = "gem"
    CASH = "cash"


class Transaction(BaseModel):
    """Firestore transactions/{txId} 문서"""
    tx_id: str
    uid: str
    type: TransactionType
    currency: CurrencyType
    amount: int                          # 양수=수입, 음수=지출
    balance_after: int                   # 거래 후 잔액

    content_id: Optional[str] = None     # 관련 콘텐츠 ID
    consumer_uid: Optional[str] = None  # 크리에이터 수익의 경우 소비자 uid
    expires_at: Optional[datetime] = None  # 코인 유효기간

    created_at: datetime
    note: Optional[str] = None
