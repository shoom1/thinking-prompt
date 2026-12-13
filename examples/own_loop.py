#!/usr/bin/env python3
"""
Your own input loop: async with session runs the app, prompt_async() reads
each input, query() runs it as the query Ctrl+C cancels.

Type while a reply is running: the line waits under the prompt and runs
next (input_while_busy="queue"); Up on an empty prompt takes it back.
"/bg TEXT" runs a reply as a background task beside the next input.
Ctrl+C cancels the running reply (and the lines queued behind it);
/exit, /quit or Ctrl+D exits.
"""
import asyncio

from thinking_prompt import AppInfo, ThinkingPromptSession


async def main() -> None:
    session = ThinkingPromptSession(
        app_info=AppInfo(name="Own loop", welcome_message="Type anything; /bg TEXT runs beside; /exit quits."),
        input_while_busy="queue",
    )
    jobs: set[asyncio.Task[None]] = set()
    count = 0

    async def reply(text: str) -> None:
        async with session.thinking(title=f"Replying to {text!r}") as box:
            for step in range(1, 6):
                box.append(f"step {step}/5\n")
                await asyncio.sleep(0.6)
        session.add_response(f"Done: {text}")

    def report(job: asyncio.Task[None]) -> None:
        # A background job's error has nowhere else to go: its box ends as
        # if it had finished, and asyncio says nothing until the app exits.
        if not job.cancelled() and job.exception() is not None:
            session.add_error(f"Background reply failed: {job.exception()!r}")

    async with session:
        while True:
            try:
                text = await session.prompt_async()
            except EOFError:  # Ctrl+D, exit(), or stdin closed
                break
            if text.strip() in ("/exit", "/quit"):
                break
            count += 1
            if text.startswith("/bg "):
                job = asyncio.create_task(reply(text[4:]))
                jobs.add(job)
                job.add_done_callback(jobs.discard)
                job.add_done_callback(report)
            elif text.strip():
                await session.query(reply(text))
        for job in jobs:
            job.cancel()
    print(f"{count} inputs.")


if __name__ == "__main__":
    asyncio.run(main())
