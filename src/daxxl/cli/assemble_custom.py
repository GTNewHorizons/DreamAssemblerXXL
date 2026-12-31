import asyncclick as click
from httpx import AsyncClient

from daxxl.app_context import AppContext
from daxxl.cli.assemble_release import verified_assembler
from daxxl.defs import Side


@click.command()
@click.argument("release_name")
async def assemble_custom(release_name: str) -> None:
    """Build the ZIP and Prism archives delivered by the custom workflow."""
    async with AsyncClient(http2=True) as client:
        assembler = await verified_assembler(AppContext(client), release_name)
        for side in (Side.SERVER, Side.SERVER_JAVA9):
            await assembler.assemble_zip(side)
        for side in (Side.CLIENT, Side.CLIENT_JAVA9):
            await assembler.assemble_prism(side)


if __name__ == "__main__":
    assemble_custom()
