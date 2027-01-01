"""Daily check that a job can start, write its data and read the settings."""

from runner import config


def run(ctx):
    probe = ctx.data_dir / "probe"
    probe.write_text("ok", encoding="utf-8")
    probe.unlink()
    if not config.load_settings().get(config.CHAT_WEBHOOK):
        return f"Data folder works. {config.CHAT_WEBHOOK} is not set, so no Chat messages are sent."
    return "Data folder and settings work."
