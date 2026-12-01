from trammel.core.modules import MenuEntry, ModuleConfig, ModuleManifest, Permission


class ShopConfig(ModuleConfig):
    name = "trammel.shop"
    label = "shop"
    verbose_name = "Machines and materials"

    manifest = ModuleManifest(
        key="shop",
        name="Machines and materials",
        version="0.1.0",
        description="Machines with hourly rates, and the materials price list used for quoting.",
        urls="trammel.shop.urls",
        url_prefix="shop",
        api_router="trammel.shop.api.router",
        attachable=(
            ("shop.Machine", "shop.view"),
            ("shop.Material", "shop.view"),
            ("shop.Vendor", "shop.view"),
        ),
        permissions=(
            Permission("shop.view", "View machines, materials and vendors", read=True),
            Permission("shop.manage_machines", "Add, edit, archive and delete machines"),
            Permission(
                "shop.manage_materials",
                "Add, edit, archive and delete materials, and see what they cost",
            ),
            Permission("shop.manage_vendors", "Add, edit, archive and delete vendors"),
        ),
        menu=(
            MenuEntry("Machines", "shop:machines", "shop.view", "admin", 25),
            MenuEntry("Materials", "shop:materials", "shop.view", "main", 55, hidden_with="stock"),
            # Vendors live under Purchasing while it is on.
            MenuEntry(
                "Vendors", "shop:vendors", "shop.view", "admin", 27, hidden_with="purchasing"
            ),
        ),
    )
