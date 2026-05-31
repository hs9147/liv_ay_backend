from enum import Enum


class VideoProvider(str, Enum):
    REPLICATE = "replicate"
    FAL = "fal"
    VEO = "veo"
    KLING = "kling"
    RUNWAY = "runway"
    PIKA = "pika"
