"""Request/response schemas for the drill control API."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field


class AdvanceIn(BaseModel):
    count: int = Field(
        default=1, ge=1, le=12,
        description="Number of low-tier segments to advance the low playlist by.",
        examples=[1],
    )


class FaultIn(BaseModel):
    rendition: Literal["low", "high", "standby"] = Field(
        default="high", description="Which tier the injected fault targets."
    )
    segment: Optional[int] = Field(
        default=None, ge=0, le=11,
        description="Segment index on the shared program grid (0-based). "
                    "Mutually alternative with segment_time.",
        examples=[4],
    )
    segment_time: Optional[float] = Field(
        default=None, ge=0.0, le=24.0,
        description="Program time in seconds; converted to segment index by rounding.",
        examples=[8.0],
    )
    kind: Literal["delay", "error"] = Field(
        description="delay: origin holds the response for delay_seconds; "
                    "error: origin returns HTTP 500 on the segment GET."
    )
    delay_seconds: float = Field(
        default=1.0, ge=0.0, le=30.0,
        description="Delay duration for kind=delay.",
    )
    once: Optional[bool] = Field(
        default=None,
        description="Auto-consume after the first matching request. "
                    "Defaults to true for delay, false (persistent) for error.",
    )
    note: str = Field(default="", max_length=200, description="Optional operator note.")

    model_config = {
        "json_schema_extra": {
            "examples": [
                {"rendition": "high", "segment": 4, "kind": "error",
                 "note": "inject read failure on high seg 4"},
                {"rendition": "high", "segment": 5, "kind": "delay",
                 "delay_seconds": 2.5, "once": True,
                 "note": "late high segment"},
            ]
        }
    }


class RetryIn(BaseModel):
    segment: Optional[int] = Field(
        default=None, ge=0, le=11,
        description="Segment to re-queue; omit to retry every non-ready high segment.",
    )


class StandbyScheduleIn(BaseModel):
    first: int = Field(
        ge=1, le=9,
        description="尚未发布的首个替换分片号（低档时间网格，0-based）。两片替换窗口 "
                    "[first, first+2) 前后必须各留至少一片原节目，因此取值 1..9。",
        examples=[4],
    )
    fetch_mode: Literal["parallel", "serial"] = Field(
        default="parallel",
        description="两片备播 TS 的回源方式：parallel 并行 GET，serial 串行 GET。",
    )
    delay_seconds: Optional[list[float]] = Field(
        default=None,
        description="可选，两片各自的取片前延迟秒数（长度必须为 2，0..30）；"
                    "用于演练慢回源，回源期间直播照常推进。",
        examples=[[2.0, 0.0]],
    )
    fail_segment: Optional[int] = Field(
        default=None, ge=0, le=11,
        description="可选，强制该片备播读取失败（也可用 /api/faults 对 standby 档位注入）。",
    )
    note: str = Field(default="", max_length=200, description="Optional operator note.")

    model_config = {
        "json_schema_extra": {
            "examples": [
                {"first": 4, "fetch_mode": "parallel",
                 "note": "备播替换 seg4/seg5，前后各留原节目"},
                {"first": 3, "fetch_mode": "serial", "delay_seconds": [2.5, 0.0],
                 "note": "串行慢回源，观察直播推进与错过切入"},
            ]
        }
    }


class MessageOut(BaseModel):
    ok: bool = True
    message: str
    data: Optional[dict] = None
