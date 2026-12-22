"""Reflex configuration."""

import reflex as rx

config = rx.Config(
    app_name="dashboard",
    env=rx.Env.DEV,
    # A single-page internal dashboard behind the management network has nothing
    # to gain from a sitemap; disabling it also silences the startup warning.
    disable_plugins=[rx.plugins.SitemapPlugin],
    # The theme belongs here, not in `rx.App(theme=...)`: that argument is
    # deprecated as of Reflex 0.9.0 and removed in 1.0.
    plugins=[
        rx.plugins.RadixThemesPlugin(
            theme=rx.theme(appearance="inherit", has_background=True, accent_color="cyan")
        )
    ],
)
