from urllib.parse import urljoin

from majordom_integration_sdk.schemas.device import ProductIdentity


def product_identity(properties: dict[str, str | None]) -> ProductIdentity | None:
    """What a node's mDNS TXT says it is: its project (`author.name`), and the picture next to its package."""
    if not (project := properties.get("project_name")):
        return None
    author = project.partition(".")[0] if "." in project else None
    package = properties.get("package_import_url")
    return ProductIdentity(
        namespace="esphome",
        model=project,
        manufacturer=author,
        image_url=picture_url(package) if package else None,
    )


def picture_url(package_import_url: str) -> str | None:
    """`product.png` in the package's folder: `github://owner/repo/path/file.yaml@ref` or an https URL."""
    if package_import_url.startswith("github://"):
        location, _, ref = package_import_url.removeprefix("github://").partition("@")
        owner, repo, *path = location.split("/")
        folder = "/".join([owner, repo, ref or "HEAD", *path[:-1]])
        return f"https://raw.githubusercontent.com/{folder}/product.png"
    if package_import_url.startswith("https://"):
        return urljoin(package_import_url, "product.png")
    return None
