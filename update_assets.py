import asyncclick as click
import httpx

from daxxl.app_context import AppContext


@click.command()
async def cleanup_maven_urls():
    async with httpx.AsyncClient(http2=True) as client:
        context = AppContext(client)

        for mod in context.assets.mods:
            for version in mod.versions:
                if version.maven_url and "github.com" in version.maven_url:
                    version.maven_url = None
        context.asset_service.save_assets()


if __name__ == "__main__":
    cleanup_maven_urls()
