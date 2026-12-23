import asyncclick as click
from colorama import Fore
from httpx import AsyncClient

from daxxl.app_context import AppContext
from daxxl.assembler.assembler_controller import ReleaseAssemblerController
from daxxl.defs import Side


async def verified_assembler(context: AppContext, release_name: str) -> ReleaseAssemblerController:
    release = context.release_service.get_release(release_name)
    if release is None:
        raise click.ClickException(f"Release {Fore.LIGHTRED_EX}{release_name}{Fore.RESET} not found")
    await context.downloader.download_release(release)
    return ReleaseAssemblerController(context, release)


@click.command()
@click.argument("side", type=click.Choice([Side.CLIENT, Side.CLIENT_JAVA9, Side.SERVER, Side.SERVER_JAVA9]))
@click.argument("release_name")
@click.option("--verbose", default=False, is_flag=True)
async def assemble_release(side: Side, release_name: str, verbose: bool) -> None:
    async with AsyncClient(http2=True) as client:
        assembler = await verified_assembler(AppContext(client), release_name)
        await assembler.assemble(side, verbose=verbose)


if __name__ == "__main__":
    assemble_release()
