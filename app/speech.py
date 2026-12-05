"""Распознавание голосовых врача: Whisper (faster-whisper) локально, без внешних сервисов и ключей."""
from __future__ import annotations

import asyncio
import logging
import os

os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
from pathlib import Path

from app.pricing import PriceList

log = logging.getLogger(__name__)


class Transcriber:
    def __init__(self, prices: PriceList, model: str | None = None) -> None:
        self.model_name = model or os.getenv("WHISPER_MODEL", "small")
        self._model = None
        # подсказка со словами из прайса: Whisper лучше узнаёт «синулокс», «премоляр», «катетер»
        words = {s for it in prices.items.values() for s in it.synonyms if len(s) > 3}
        self.prompt = ("Врач ветклиники диктует изменения сметы, например: по Ричу, синулокс 250 мг, семь таблеток; "
                       "наркоз ещё 30 минут. Термины: " + ", ".join(sorted(words))[:600])

    def _load(self):
        if self._model is None:
            from faster_whisper import WhisperModel
            log.info("загружаю Whisper %s", self.model_name)
            self._model = WhisperModel(self.model_name, device="cpu", compute_type="int8")
        return self._model

    def _run(self, path: str) -> str:
        segments, _ = self._load().transcribe(path, language="ru", beam_size=5, vad_filter=True,
                                              initial_prompt=self.prompt)
        return " ".join(s.text.strip() for s in segments).strip()

    async def transcribe(self, path: Path | str) -> str:
        return await asyncio.to_thread(self._run, str(path))

    async def warm_up(self) -> None:
        await asyncio.to_thread(self._load)
