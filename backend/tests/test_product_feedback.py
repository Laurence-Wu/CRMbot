import asyncio
import json

from test_api import _make_agent_daemon
from test_beeper_experience import _add_signal, _add_topic


def test_feedback_uses_concrete_user_reports_and_excludes_official_progress(tmp_path):
    daemon = _make_agent_daemon(tmp_path)
    store = daemon.db
    store.create_project_group(slug="comfyui", name="ComfyUI")
    store.upsert_monitored_source("comfyui", "x_handle", "comfyui", "ComfyUI on X")
    with store.connect() as conn:
        mixed = _add_topic(conn, "comfyui", "Official Ideogram launch announcement")
        official_only = _add_topic(conn, "comfyui", "Comfy Desktop Apps launched")
        records = [
            (mixed, "github_issue", "tracked", "https://github.com/Comfy-Org/ComfyUI/issues/4", "tester",
             "Editor does not load models from subfolders", "The editor ignores local model subfolders.", {}),
            (mixed, "x", "release", "https://x.com/comfyui/status/701", "@ComfyUI",
             "Ideogram is now integrated and fixes a crash", "Launch coverage", {}),
            (mixed, "x_post", "reply", "https://x.com/creator/status/702", "@creator",
             "Subfolder models aren't recognized", "Models inside subfolders aren't recognized by the new tools.",
             {"x_handle": "comfyui", "in_reply_to": "701"}),
            (official_only, "x_post", "release2", "https://x.com/comfyui/status/703", "@unknown",
             "Comfy Desktop Apps launched", "We are excited to announce Desktop Apps.", {}),
            (None, "reddit", "reddit-report", "https://www.reddit.com/r/comfyui/comments/sample/report/c12/", "u/editor",
             "Please add keyboard navigation", "Please add a way to pick nodes with the keyboard.",
             {"is_comment": True, "parent_url": "https://www.reddit.com/r/comfyui/comments/sample/report/"}),
            (None, "reddit", "reddit-post", "https://www.reddit.com/r/comfyui/comments/sample/report/", "u/editor",
             "Keyboard navigation missing in the editor", "I cannot use the editor with only the keyboard.", {}),
            (None, "github_pr", "unrelated-pr", "https://github.com/Comfy-Org/ComfyUI/pull/3", "dev",
             "Add Desktop Apps integration", "This ships a new integration.", {}),
        ]
        for topic, source, key, url, author, title, content, meta in records:
            row = _add_signal(conn, "comfyui", topic, source, key, url=url)
            conn.execute("""UPDATE raw_messages SET author_handle=?, title=?, sanitized_content=?,
                            metadata_json=? WHERE id=?""", (author, title, content, json.dumps(meta), row))

    async def verify():
        x = await daemon.execute_chat_command("/updates x", project_slug="comfyui")
        assert "Subfolder models aren't recognized" in x and "https://x.com/creator/status/702" in x
        assert "status/701" not in x and "status/703" not in x
        brief = await daemon.execute_chat_command("/brief", project_slug="comfyui")
        assert "Subfolder models aren't recognized" in brief and "Please add keyboard navigation" in brief
        assert "Official Ideogram launch" not in brief and "Desktop Apps" not in brief
        assert brief.index("Editor does not load models from subfolders") < brief.index("**社区评论**")
        assert "Please add keyboard navigation" in brief.split("**社区评论**", 1)[1]
        assert "Keyboard navigation missing in the editor" not in brief
        archive = await daemon.execute_chat_command("/search Desktop Apps", project_slug="comfyui")
        assert "Comfy Desktop Apps launched" in archive

    asyncio.run(verify())

    engine = daemon.engine
    feedback = engine.list_product_feedback("comfyui")
    assert [row["evidence_kind"] for row in feedback["reports"]] == ["report"]
    assert {row["platform"] for row in feedback["comments"]} == {"reddit", "x"}
    reddit = engine.list_product_feedback("comfyui", platform="reddit")
    assert not reddit["reports"]
    [comment] = reddit["comments"]
    assert comment["evidence_kind"] == "comment"
    assert comment["url"].endswith("/report/c12/")
    assert comment["parent_url"].endswith("/sample/report/")
    assert "Please add keyboard navigation" not in engine.format_briefing("comfyui", "ComfyUI", include_comments=False)


def test_empty_x_reports_disclose_comment_coverage(tmp_path):
    daemon = _make_agent_daemon(tmp_path)
    daemon.db.create_project_group(slug="comfyui", name="ComfyUI")
    daemon.db.set_setting("x_bearer_token", "")
    daemon.db.upsert_monitored_source("comfyui", "x_handle", "comfyui", "ComfyUI on X")
    response = asyncio.run(daemon.execute_chat_command("/updates x", project_slug="comfyui"))
    assert "暂无已收录的相关评论" in response and "读取帖子的回复需要连接 X API" in response
