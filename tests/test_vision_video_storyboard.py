import io
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image

from site_tgach import tagging_worker
from site_tgach.vision import _scrub_video_storyboard_artifacts, describe_image


@pytest.fixture(autouse=True)
def reset_vision_state():
    import site_tgach.vision as v

    v._GLOBAL_GEMINI_LAST_CALL = 0.0
    v._GLOBAL_GROQ_LAST_CALL = 0.0
    v._LAST_VISION_CALL_TIME.clear()
    v._LAST_VISION_MODEL_CALL.clear()
    v._MODEL_503_COOLDOWN.clear()
    v._MODEL_TRANSIENT_STREAK.clear()
    v._MODEL_404_COOLDOWN.clear()
    yield
    v._GLOBAL_GEMINI_LAST_CALL = 0.0
    v._GLOBAL_GROQ_LAST_CALL = 0.0
    v._LAST_VISION_CALL_TIME.clear()
    v._LAST_VISION_MODEL_CALL.clear()
    v._MODEL_503_COOLDOWN.clear()
    v._MODEL_TRANSIENT_STREAK.clear()
    v._MODEL_404_COOLDOWN.clear()


def _make_jpeg_bytes(color=(120, 140, 160), size=(64, 64)) -> bytes:
    img = Image.new("RGB", size, color=color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


class TestScrubVideoStoryboardArtifacts:
    def test_removes_junk_tags_and_preserves_content_tags(self):
        tags = (
            "collage, 4panel, four_panel, multiple_views, split_screen, 2x2, "
            "storyboard, montage, grid, photo_collage, 4_panels, multi_panel, "
            "4 panel, split-screen, 2×2, grid_view, four_views, split_view, "
            "4-panel, multi_view, contact_sheet, tiles, quad, grid view, contact-sheet, "
            "video, cat, indoors, jumping"
        )
        desc = "Кот прыгает по комнате."
        cleaned_tags, cleaned_desc = _scrub_video_storyboard_artifacts(tags, desc)
        assert cleaned_tags == "video, cat, indoors, jumping"
        assert cleaned_desc == "Кот прыгает по комнате."

    def test_falls_back_to_video_when_all_tags_are_junk(self):
        cleaned_tags, _ = _scrub_video_storyboard_artifacts("collage, 4panel, split_screen, 2x2", "Сцена.")
        assert cleaned_tags == "video"

    @pytest.mark.parametrize(
        ("raw_desc", "expected"),
        [
            (
                "На изображении представлен коллаж из четырёх кадров, мужчина идёт по улице.",
                "Мужчина идёт по улице.",
            ),
            (
                "Изображение представляет собой коллаж из четырех фотографий, на которых показан кот на диване.",
                "Показан кот на диване.",
            ),
            (
                "Изображение представляет собой коллаж из четырех фотографий, на которых показано, как собака бежит.",
                "Собака бежит.",
            ),
            (
                "Коллаж из четырёх кадров видеозаписи, демонстрирующий танец девушки в комнате.",
                "Видео демонстрирует танец девушки в комнате.",
            ),
            (
                "Коллаж из четырёх кадров видеозаписи, демонстрирующий, как машина поворачивает.",
                "Машина поворачивает.",
            ),
            (
                "Коллаж из четырех кадров с мужчиной у доски.",
                "Видеозапись с мужчиной у доски.",
            ),
            (
                "На данном коллаже изображён человек в куртке.",
                "На видео изображён человек в куртке.",
            ),
            (
                "На данном коллаже из четырёх кадров, на которых человек прыгает.",
                "Человек прыгает.",
            ),
            (
                "Данный коллаж из четырёх кадров показывает сцену ремонта.",
                "Видео показывает сцену ремонта.",
            ),
            (
                "Коллаж из 4 кадров: девушка смеётся на кухне.",
                "Девушка смеётся на кухне.",
            ),
            (
                "Коллаж из четырёх кадров.",
                "Видеозапись.",
            ),
            (
                "Четыре кадра, на которых мужчина идёт по улице.",
                "Мужчина идёт по улице.",
            ),
            (
                "Четыре кадра из видео, на которых показано, как кот прыгает.",
                "Кот прыгает.",
            ),
            (
                "На четырёх кадрах изображён кот на диване.",
                "На видео изображён кот на диване.",
            ),
            (
                "На четырех кадрах изображена девушка у окна.",
                "На видео изображена девушка у окна.",
            ),
            (
                "На четырёх кадрах показано, как собака бежит.",
                "Собака бежит.",
            ),
            (
                "Скриншоты из видео, объединённые в сетку 2x2: кот прыгает.",
                "Кот прыгает.",
            ),
            (
                "Скриншоты из видео, объединённые в коллаж, показывают машину.",
                "Видео показывает машину.",
            ),
            (
                "Скриншоты из видео, объединенные в четыре панели, на которых идёт дождь.",
                "Идёт дождь.",
            ),
            (
                "Изображение разделено на четыре части, на каждой из которых показан танцор.",
                "Показан танцор.",
            ),
            (
                "Изображение разделено на четыре секции: девушка смеётся.",
                "Девушка смеётся.",
            ),
            (
                "Изображение разделено на 4 части с мужчиной у доски.",
                "Видеозапись с мужчиной у доски.",
            ),
            (
                "Коллаж из 4 снимков, на которых показана улица.",
                "Показана улица.",
            ),
            (
                "Коллаж из 4 снимков показывает улицу.",
                "Видео показывает улицу.",
            ),
            (
                "На коллаже изображён кот в коробке.",
                "На видео изображён кот в коробке.",
            ),
            (
                "На коллаже показана машина.",
                "На видео показана машина.",
            ),
            (
                "Видеоколлаж показывает танец.",
                "Видео показывает танец.",
            ),
            (
                "Видеоколлаж из четырёх кадров, на которых человек прыгает.",
                "Человек прыгает.",
            ),
            (
                "На видеоколлаже изображён самолёт.",
                "На видео изображён самолёт.",
            ),
            (
                "Кот спит на диване под пледом.",
                "Кот спит на диване под пледом.",
            ),
        ],
    )
    def test_cleans_russian_storyboard_boilerplate(self, raw_desc: str, expected: str):
        _, cleaned_desc = _scrub_video_storyboard_artifacts("video, cat", raw_desc)
        assert cleaned_desc == expected


class TestDescribeImageStoryboard:
    @pytest.mark.asyncio
    @patch("site_tgach.vision.prepare_image_for_analysis", return_value=(b"fake_jpeg_bytes", None))
    @patch("site_tgach.vision._call_gemini_native")
    @patch("site_tgach.vision.google_pool.get_all_active_tokens", return_value=["test-gemini-key"])
    @patch("site_tgach.vision.groq_pool.get_all_active_tokens", return_value=["test-groq-key"])
    async def test_storyboard_flag_injects_gemini_prompt_and_scrubs_output(
        self, _mock_groq, _mock_google, mock_gemini_call, _mock_prep
    ):
        mock_gemini_call.return_value = (
            json.dumps(
                {
                    "tags": "collage, 4panel, multiple_views, split_screen, 2x2, man, outdoors, street",
                    "description": "Изображение представляет собой коллаж из четырех кадров, на которых мужчина идёт по улице.",
                },
                ensure_ascii=False,
            ),
            "stop",
        )

        res = await describe_image("/dummy/video_grid.jpg", source="TAGGER", is_video_storyboard=True)
        parsed = json.loads(res)
        prompt_text = mock_gemini_call.call_args.kwargs["prompt_text"]

        assert "2x2 keyframe storyboard" in prompt_text
        assert "10%" in prompt_text and "35%" in prompt_text and "65%" in prompt_text and "85%" in prompt_text
        assert "NOT a photo collage" in prompt_text
        assert "коллаж" in prompt_text.lower()
        assert parsed["tags"] == "man, outdoors, street"
        assert "collage" not in parsed["tags"]
        assert "4panel" not in parsed["tags"]
        assert parsed["description"] == "Мужчина идёт по улице."

    @pytest.mark.asyncio
    @patch("site_tgach.vision.prepare_image_for_analysis", return_value=(b"fake_jpeg_bytes", None))
    @patch("site_tgach.vision._call_gemini_native")
    @patch("site_tgach.vision.AsyncOpenAI")
    @patch("site_tgach.vision.google_pool.get_all_active_tokens", return_value=[])
    @patch("site_tgach.vision.groq_pool.get_all_active_tokens", return_value=["test-groq-key"])
    async def test_storyboard_flag_injects_groq_prompt_and_scrubs_output(
        self, _mock_groq, _mock_google, mock_openai_cls, _mock_gemini, _mock_prep
    ):
        mock_client = AsyncMock()
        mock_choice = MagicMock()
        mock_choice.finish_reason = "stop"
        mock_choice.message.content = json.dumps(
            {
                "tags": "collage, 4panel, storyboard",
                "description": "Коллаж из четырёх кадров видеозаписи, демонстрирующий полёт дрона.",
            },
            ensure_ascii=False,
        )
        mock_client.chat.completions.create.return_value = MagicMock(choices=[mock_choice])
        mock_openai_cls.return_value = mock_client

        res = await describe_image("/dummy/video_grid.jpg", source="TAGGER", is_video_storyboard=True)
        parsed = json.loads(res)
        sent_messages = mock_client.chat.completions.create.call_args.kwargs["messages"]
        prompt_text = sent_messages[0]["content"][0]["text"]

        assert "2x2 keyframe storyboard" in prompt_text
        assert parsed["tags"] == "video"
        assert parsed["description"] == "Видео демонстрирует полёт дрона."

    @pytest.mark.asyncio
    @patch("site_tgach.vision.prepare_image_for_analysis", return_value=(b"fake_jpeg_bytes", None))
    @patch("site_tgach.vision._call_gemini_native")
    @patch("site_tgach.vision.google_pool.get_all_active_tokens", return_value=["test-gemini-key"])
    @patch("site_tgach.vision.groq_pool.get_all_active_tokens", return_value=[])
    async def test_default_false_preserves_genuine_collage_tags_and_description(
        self, _mock_groq, _mock_google, mock_gemini_call, _mock_prep
    ):
        raw_tags = "collage, 4panel, grid_view, four_views, split_view, 4-panel, multi_view, contact_sheet, tiles, quad, meme, wojak"
        raw_desc = "На коллаже изображён кот в коробке."
        mock_gemini_call.return_value = (
            json.dumps({"tags": raw_tags, "description": raw_desc}, ensure_ascii=False),
            "stop",
        )

        res = await describe_image("/dummy/meme_collage.jpg", source="SITE")
        parsed = json.loads(res)
        prompt_text = mock_gemini_call.call_args.kwargs["prompt_text"]

        assert "2x2 keyframe storyboard" not in prompt_text
        assert parsed["tags"] == raw_tags
        assert parsed["description"] == raw_desc


class TestTaggingWorkerStoryboardPropagation:
    def test_process_image_cpu_with_meta_flags_video_storyboard_only_for_grid(self):
        fake_mp4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 64
        grid_jpeg = _make_jpeg_bytes(size=(768, 768))
        static_jpeg = _make_jpeg_bytes(size=(128, 128))

        with patch.object(
            tagging_worker, "_extract_video_frame_with_meta", return_value=(grid_jpeg, True)
        ):
            res, err, is_sb = tagging_worker._process_image_cpu_with_meta(fake_mp4)
        assert err is None
        assert res is not None and res[3]
        assert is_sb is True

        with patch.object(
            tagging_worker, "_extract_video_frame_with_meta", return_value=(grid_jpeg, False)
        ):
            res_single, err_single, is_sb_single = tagging_worker._process_image_cpu_with_meta(fake_mp4)
        assert err_single is None
        assert res_single is not None
        assert is_sb_single is False

        res_static, err_static, is_sb_static = tagging_worker._process_image_cpu_with_meta(static_jpeg)
        assert err_static is None
        assert res_static is not None
        assert is_sb_static is False

    @pytest.mark.asyncio
    async def test_get_neuro_tags_passes_is_video_storyboard_flag(self):
        jpg = _make_jpeg_bytes()
        mock_desc = AsyncMock(return_value='{"tags": "video", "description": "Клип."}')
        with patch("site_tgach.vision.describe_image", mock_desc):
            await tagging_worker.get_neuro_tags(jpg, is_video_storyboard=True)
            assert mock_desc.call_args.kwargs["is_video_storyboard"] is True
            assert mock_desc.call_args.kwargs["caption"] == "Generate tags for this video"

            await tagging_worker.get_neuro_tags(jpg, is_video_storyboard=False)
            assert mock_desc.call_args.kwargs["is_video_storyboard"] is False
            assert mock_desc.call_args.kwargs["caption"] == "Generate tags for this image"
