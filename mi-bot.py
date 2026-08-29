"""Mango Bird's Discord client, slash commands, and community events."""

from __future__ import annotations

import logging
import time

import discord
from discord import app_commands
from discord.ext import commands

from .community import (
    DECORATIVE_SEPARATOR,
    default_member_message_config,
    level_for_xp,
    level_profile_embed,
    level_ranking_embed,
    level_up_embed,
    member_message_content,
    member_message_embed,
    update_member_message_config,
)
from .community_config import (
    LevelConfig,
    MemberMessageConfig,
    community_config_store,
)
from .config import Settings
from .embed_builder import LinkButtonView, custom_embed, valid_http_url
from .games import (
    PptView,
    game_stats_store,
    ppt_start_embed,
    ppt_stats_embed,
)
from .moderation import moderation_error_embed, purge_result_embed
from .presentation import MangoBirdPresentationView, presentation_embed
from .ticket_config import ticket_config_store
from .tickets import (
    TicketPanelView,
    TicketView,
    _decorated_message as decorated_ticket_message,
    ticket_config_embed,
    ticket_panel_embed,
)

LOGGER = logging.getLogger("mango_bird")


def _can_manage_staff(member: discord.Member) -> bool:
    """Allow administrators or the server's configured support role."""
    if member.guild_permissions.administrator:
        return True
    config = ticket_config_store.get(member.guild.id)
    return config is not None and any(
        role.id == config.staff_role_id for role in member.roles
    )


def _member_message_status(config: MemberMessageConfig, kind: str) -> str:
    """Describe a saved welcome/goodbye configuration in Spanish."""
    name = "bienvenida" if kind == "welcome" else "despedida"
    state = "activado" if config.enabled else "desactivado"
    embed_state = "activado" if config.embed_enabled else "desactivado"
    return (
        f"La configuración de {name} fue guardada correctamente.\n\n"
        f"-# `🌴` 𓈒 ⁀ Estado: **{state}**\n"
        f"-# `🌿` 𓈒 ⁀ Embed: **{embed_state}**\n"
        f"-# `🪴` 𓈒 ⁀ Las variables disponibles son `{{user}}`, `{{username}}`, "
        f"`{{server}}`, `{{member_count}}` y `{{avatar}}`."
    )


class MangoBird(commands.Bot):
    """Discord bot configured for slash commands and community events."""

    def __init__(self, settings: Settings) -> None:
        # Members and message content are required for welcome/goodbye events
        # and XP tracking. They must also be enabled in Discord's bot settings.
        intents = discord.Intents.default()
        intents.members = True
        intents.message_content = True
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            description="Un bot amigable que crece con comandos slash.",
        )
        self.settings = settings
        self._xp_cooldowns: dict[tuple[int, int], float] = {}
        self._presentation_view_registered = False

    async def setup_hook(self) -> None:
        """Register persistent views and synchronize slash commands."""
        self.add_view(TicketPanelView(self))
        self.add_view(TicketView())

        if self.settings.guild_id is not None:
            guild = discord.Object(id=self.settings.guild_id)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            LOGGER.info(
                "Synced %d slash command(s) to development server %s.",
                len(synced),
                self.settings.guild_id,
            )
            return

        synced = await self.tree.sync()
        LOGGER.info("Synced %d global slash command(s).", len(synced))

    async def on_ready(self) -> None:
        """Log the connected bot identity."""
        if self.user is not None:
            if not self._presentation_view_registered:
                self.add_view(MangoBirdPresentationView(self))
                self._presentation_view_registered = True
            LOGGER.info("Connected to Discord as %s (ID: %s).", self.user, self.user.id)

    async def on_member_join(self, member: discord.Member) -> None:
        """Send the server's configured welcome message."""
        await self._send_member_message(member, "welcome")

    async def on_member_remove(self, member: discord.Member) -> None:
        """Send the server's configured goodbye message."""
        await self._send_member_message(member, "goodbye")

    async def _send_member_message(
        self, member: discord.Member, kind: str
    ) -> None:
        """Resolve and send one independent server configuration."""
        config = community_config_store.get_member_message(member.guild.id, kind)
        if config is None or not config.enabled:
            return

        channel = member.guild.get_channel(config.channel_id)
        if not isinstance(channel, discord.TextChannel):
            LOGGER.warning(
                "Configured %s channel is unavailable in guild %s.",
                kind,
                member.guild.id,
            )
            return

        member_count = member.guild.member_count or 0
        content = member_message_content(config, member, member_count)
        embed = member_message_embed(config, member, member_count)
        if content is None and embed is None:
            return

        try:
            await channel.send(content=content, embed=embed)
        except discord.Forbidden:
            LOGGER.warning("Missing permission to send %s message in guild %s.", kind, member.guild.id)
        except discord.HTTPException:
            LOGGER.warning("Discord rejected the configured %s message in guild %s.", kind, member.guild.id)

    async def on_message(self, message: discord.Message) -> None:
        """Respond to direct mentions and award XP with a cooldown."""
        if (
            client_user := self.user
        ) is not None and not message.author.bot and any(
            mentioned.id == client_user.id for mentioned in message.mentions
        ):
            try:
                await message.channel.send(
                    embed=presentation_embed(str(client_user.display_avatar.url)),
                    view=MangoBirdPresentationView(self),
                )
            except discord.Forbidden:
                LOGGER.warning(
                    "Missing permission to answer a Mango Bird mention in channel %s.",
                    message.channel.id,
                )
            except discord.HTTPException:
                LOGGER.warning(
                    "Discord rejected the Mango Bird mention response in channel %s.",
                    message.channel.id,
                )

        if (
            message.guild is not None
            and isinstance(message.author, discord.Member)
            and not message.author.bot
        ):
            config = community_config_store.get_level_config(message.guild.id)
            key = (message.guild.id, message.author.id)
            now = time.monotonic()
            last_award = self._xp_cooldowns.get(key, 0.0)

            if config.enabled and now - last_award >= config.cooldown_seconds:
                before = community_config_store.get_level(
                    message.guild.id, message.author.id
                )
                next_level = level_for_xp(before.xp + config.xp_amount)
                after = community_config_store.add_xp(
                    message.guild.id,
                    message.author.id,
                    config.xp_amount,
                    next_level,
                )
                self._xp_cooldowns[key] = now

                if after.level > before.level and config.announce_enabled:
                    announcement_channel = (
                        message.guild.get_channel(config.announcement_channel_id)
                        if config.announcement_channel_id
                        else message.channel
                    )
                    if isinstance(announcement_channel, discord.abc.Messageable):
                        try:
                            await announcement_channel.send(
                                content=message.author.mention,
                                embed=level_up_embed(message.author, after),
                            )
                        except discord.Forbidden:
                            LOGGER.warning(
                                "Missing permission for level announcement in guild %s.",
                                message.guild.id,
                            )
                        except discord.HTTPException:
                            LOGGER.warning(
                                "Discord rejected level announcement in guild %s.",
                                message.guild.id,
                            )

        await self.process_commands(message)


def build_bot(settings: Settings) -> MangoBird:
    """Create Mango Bird and register every slash command."""
    client = MangoBird(settings)

    @client.tree.command(
        name="ping", description="Comprueba si Mango Bird está despierto."
    )
    async def ping(interaction: discord.Interaction) -> None:
        """Reply with the bot's WebSocket latency."""
        latency_ms = round(client.latency * 1000)
        await interaction.response.send_message(
            f"Pong. Mango Bird está despierto con {latency_ms} ms de latencia."
        )

    @client.tree.command(name="about", description="Descubre qué puede hacer Mango Bird.")
    async def about(interaction: discord.Interaction) -> None:
        """Introduce the bot."""
        await interaction.response.send_message(
            "Soy Mango Bird, un bot de Discord que crece con comandos útiles. "
            "Prueba `/ping` para comprobar mi conexión."
        )

    @client.tree.command(name="ticket", description="Publica el panel de soporte.")
    @app_commands.guild_only()
    async def ticket(interaction: discord.Interaction) -> None:
        """Publish the decorated ticket panel."""
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                decorated_ticket_message(
                    "Este comando solo puede utilizarse dentro de un servidor.", "🌿"
                ),
                ephemeral=True,
            )
            return

        if not interaction.user.guild_permissions.manage_guild and not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                decorated_ticket_message(
                    "No tienes permiso para publicar el panel de tickets.", "🛡️"
                ),
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            embed=ticket_panel_embed(),
            view=TicketPanelView(client),
        )

    @client.tree.command(
        name="ticket-config",
        description="Configura la categoría y el rol de soporte.",
    )
    @app_commands.guild_only()
    @app_commands.describe(
        category="Categoría donde se crearán los tickets.",
        staff_role="Rol cuyos miembros gestionarán los tickets.",
    )
    async def ticket_config(
        interaction: discord.Interaction,
        category: discord.CategoryChannel,
        staff_role: discord.Role,
    ) -> None:
        """Configure this server's private ticket resources."""
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                decorated_ticket_message(
                    "Este comando solo puede utilizarse dentro de un servidor.", "🌿"
                ),
                ephemeral=True,
            )
            return

        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                decorated_ticket_message(
                    "Solo los administradores pueden configurar el sistema de tickets.",
                    "🛡️",
                ),
                ephemeral=True,
            )
            return

        if staff_role.is_default():
            await interaction.response.send_message(
                decorated_ticket_message(
                    "Debes elegir un rol de Staff/Support, no @everyone.", "🛡️"
                ),
                ephemeral=True,
            )
            return

        ticket_config_store.save(
            guild_id=interaction.guild.id,
            category_id=category.id,
            staff_role_id=staff_role.id,
        )
        await interaction.response.send_message(
            embed=ticket_config_embed(category, staff_role),
            ephemeral=True,
        )

    @client.tree.command(
        name="welcome-config",
        description="Configura los mensajes de bienvenida.",
    )
    @app_commands.guild_only()
    @app_commands.rename(
        channel="canal",
        enabled="habilitado",
        message="mensaje",
        embed_enabled="embed",
        embed_title="titulo",
        embed_description="descripcion",
        embed_footer="pie",
        embed_thumbnail="miniatura",
        embed_image="imagen",
    )
    @app_commands.describe(
        channel="Canal donde se enviará la bienvenida.",
        enabled="Activa o desactiva las bienvenidas.",
        message="Mensaje opcional. Variables: {user}, {username}, {server}, {member_count}, {avatar}.",
        embed_enabled="Activa o desactiva el embed.",
        embed_title="Título del embed.",
        embed_description="Descripción del embed.",
        embed_footer="Pie del embed.",
        embed_thumbnail="URL de la miniatura.",
        embed_image="URL de la imagen grande. Puede usar {avatar}.",
    )
    async def welcome_config(
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        enabled: bool | None = None,
        message: str | None = None,
        embed_enabled: bool | None = None,
        embed_title: str | None = None,
        embed_description: str | None = None,
        embed_footer: str | None = None,
        embed_thumbnail: str | None = None,
        embed_image: str | None = None,
    ) -> None:
        """Save one server's welcome settings."""
        if not await _require_admin(interaction):
            return
        current = community_config_store.get_member_message(
            interaction.guild.id, "welcome"  # type: ignore[union-attr]
        )
        config = update_member_message_config(
            current,
            interaction.guild.id,  # type: ignore[union-attr]
            channel.id,
            "welcome",
            enabled=enabled,
            message=message,
            embed_enabled=embed_enabled,
            embed_title=embed_title,
            embed_description=embed_description,
            embed_footer=embed_footer,
            embed_thumbnail=embed_thumbnail,
            embed_image=embed_image,
        )
        community_config_store.save_member_message("welcome", config)
        await interaction.response.send_message(
            decorated_ticket_message(_member_message_status(config, "welcome"), "🌴"),
            ephemeral=True,
        )

    @client.tree.command(
        name="welcome-test",
        description="Prueba la bienvenida configurada.",
    )
    @app_commands.guild_only()
    async def welcome_test(interaction: discord.Interaction) -> None:
        """Preview a welcome message privately."""
        if not await _require_admin(interaction):
            return
        config = community_config_store.get_member_message(
            interaction.guild.id, "welcome"  # type: ignore[union-attr]
        )
        if config is None:
            await interaction.response.send_message(
                decorated_ticket_message(
                    "Configura primero la bienvenida con `/welcome-config`.", "🪴"
                ),
                ephemeral=True,
            )
            return
        member = interaction.user
        if not isinstance(member, discord.Member):
            return
        await interaction.response.send_message(
            content=member_message_content(
                config, member, interaction.guild.member_count or 0  # type: ignore[union-attr]
            ),
            embed=member_message_embed(
                config, member, interaction.guild.member_count or 0  # type: ignore[union-attr]
            ),
            ephemeral=True,
        )

    @client.tree.command(
        name="goodbye-config",
        description="Configura los mensajes de despedida.",
    )
    @app_commands.guild_only()
    @app_commands.rename(
        channel="canal",
        enabled="habilitado",
        message="mensaje",
        embed_enabled="embed",
        embed_title="titulo",
        embed_description="descripcion",
        embed_footer="pie",
        embed_thumbnail="miniatura",
        embed_image="imagen",
    )
    @app_commands.describe(
        channel="Canal donde se enviará la despedida.",
        enabled="Activa o desactiva las despedidas.",
        message="Mensaje opcional. Variables: {user}, {username}, {server}, {member_count}, {avatar}.",
        embed_enabled="Activa o desactiva el embed.",
        embed_title="Título del embed.",
        embed_description="Descripción del embed.",
        embed_footer="Pie del embed.",
        embed_thumbnail="URL de la miniatura.",
        embed_image="URL de la imagen grande.",
    )
    async def goodbye_config(
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        enabled: bool | None = None,
        message: str | None = None,
        embed_enabled: bool | None = None,
        embed_title: str | None = None,
        embed_description: str | None = None,
        embed_footer: str | None = None,
        embed_thumbnail: str | None = None,
        embed_image: str | None = None,
    ) -> None:
        """Save one server's goodbye settings."""
        if not await _require_admin(interaction):
            return
        current = community_config_store.get_member_message(
            interaction.guild.id, "goodbye"  # type: ignore[union-attr]
        )
        config = update_member_message_config(
            current,
            interaction.guild.id,  # type: ignore[union-attr]
            channel.id,
            "goodbye",
            enabled=enabled,
            message=message,
            embed_enabled=embed_enabled,
            embed_title=embed_title,
            embed_description=embed_description,
            embed_footer=embed_footer,
            embed_thumbnail=embed_thumbnail,
            embed_image=embed_image,
        )
        community_config_store.save_member_message("goodbye", config)
        await interaction.response.send_message(
            decorated_ticket_message(_member_message_status(config, "goodbye"), "🌿"),
            ephemeral=True,
        )

    @client.tree.command(
        name="goodbye-test",
        description="Prueba la despedida configurada.",
    )
    @app_commands.guild_only()
    async def goodbye_test(interaction: discord.Interaction) -> None:
        """Preview a goodbye message privately."""
        if not await _require_admin(interaction):
            return
        config = community_config_store.get_member_message(
            interaction.guild.id, "goodbye"  # type: ignore[union-attr]
        )
        if config is None:
            await interaction.response.send_message(
                decorated_ticket_message(
                    "Configura primero la despedida con `/goodbye-config`.", "🪴"
                ),
                ephemeral=True,
            )
            return
        member = interaction.user
        if not isinstance(member, discord.Member):
            return
        member_count = interaction.guild.member_count or 0  # type: ignore[union-attr]
        await interaction.response.send_message(
            content=member_message_content(config, member, member_count),
            embed=member_message_embed(config, member, member_count),
            ephemeral=True,
        )

    @client.tree.command(
        name="level-config",
        description="Configura el sistema de niveles y XP.",
    )
    @app_commands.guild_only()
    @app_commands.rename(
        enabled="habilitado",
        xp_amount="xp_por_mensaje",
        cooldown_seconds="enfriamiento",
        announce_enabled="anunciar_subidas",
        announcement_channel="canal_anuncios",
    )
    @app_commands.describe(
        enabled="Activa o desactiva el sistema de niveles.",
        xp_amount="XP entregada por mensaje válido.",
        cooldown_seconds="Segundos entre recompensas por usuario.",
        announce_enabled="Activa o desactiva los anuncios de subida.",
        announcement_channel="Canal donde se anunciarán las subidas.",
    )
    async def level_config(
        interaction: discord.Interaction,
        enabled: bool | None = None,
        xp_amount: int | None = None,
        cooldown_seconds: int | None = None,
        announce_enabled: bool | None = None,
        announcement_channel: discord.TextChannel | None = None,
    ) -> None:
        """Save one server's level settings."""
        if not await _require_admin(interaction):
            return
        current = community_config_store.get_level_config(interaction.guild.id)  # type: ignore[union-attr]
        amount = current.xp_amount if xp_amount is None else xp_amount
        cooldown = (
            current.cooldown_seconds
            if cooldown_seconds is None
            else cooldown_seconds
        )
        if not 1 <= amount <= 100:
            await interaction.response.send_message(
                decorated_ticket_message(
                    "La XP por mensaje debe estar entre 1 y 100.", "⭐"
                ),
                ephemeral=True,
            )
            return
        if not 5 <= cooldown <= 3600:
            await interaction.response.send_message(
                decorated_ticket_message(
                    "El enfriamiento debe estar entre 5 y 3600 segundos.", "🌿"
                ),
                ephemeral=True,
            )
            return

        saved = LevelConfig(
            guild_id=interaction.guild.id,  # type: ignore[union-attr]
            enabled=current.enabled if enabled is None else enabled,
            xp_amount=amount,
            cooldown_seconds=cooldown,
            announce_enabled=(
                current.announce_enabled
                if announce_enabled is None
                else announce_enabled
            ),
            announcement_channel_id=(
                current.announcement_channel_id
                if announcement_channel is None
                else announcement_channel.id
            ),
        )
        community_config_store.save_level_config(saved)
        state = "activado" if saved.enabled else "desactivado"
        announcement = (
            f"<#{saved.announcement_channel_id}>"
            if saved.announcement_channel_id
            else "el canal donde se escribió el mensaje"
        )
        await interaction.response.send_message(
            decorated_ticket_message(
                f"El sistema de niveles está **{state}**.\n\n"
                f"-# `✨` 𓈒 ⁀ XP por mensaje: **{saved.xp_amount}**\n"
                f"-# `🌿` 𓈒 ⁀ Enfriamiento: **{saved.cooldown_seconds} segundos**\n"
                f"-# `🏆` 𓈒 ⁀ Canal de anuncios: {announcement}",
                "🥭",
            ),
            ephemeral=True,
        )

    @client.tree.command(name="rank", description="Muestra el rango de un miembro.")
    @app_commands.guild_only()
    @app_commands.describe(member="Miembro cuyo rango quieres consultar.")
    async def rank(
        interaction: discord.Interaction, member: discord.Member | None = None
    ) -> None:
        """Show a member's server-specific rank."""
        await _send_profile(interaction, member, "rank")

    @client.tree.command(name="nivel", description="Muestra tu nivel actual.")
    @app_commands.guild_only()
    async def nivel(interaction: discord.Interaction) -> None:
        """Show the invoking member's level."""
        await _send_profile(interaction, None, "nivel")

    @client.tree.command(name="perfil", description="Muestra un perfil de nivel.")
    @app_commands.guild_only()
    @app_commands.describe(member="Miembro cuyo perfil quieres consultar.")
    async def perfil(
        interaction: discord.Interaction, member: discord.Member | None = None
    ) -> None:
        """Show a decorated member profile."""
        await _send_profile(interaction, member, "perfil")

    @client.tree.command(name="ranking", description="Muestra el ranking de niveles.")
    @app_commands.guild_only()
    async def ranking(interaction: discord.Interaction) -> None:
        """Show this server's leaderboard."""
        if interaction.guild is None:
            return
        config = community_config_store.get_level_config(interaction.guild.id)
        if not config.enabled:
            await interaction.response.send_message(
                decorated_ticket_message(
                    "El sistema de niveles está desactivado en este servidor. "
                    "Un administrador puede activarlo con `/level-config`.",
                    "🪴",
                ),
                ephemeral=True,
            )
            return
        records = community_config_store.leaderboard(interaction.guild.id)
        await interaction.response.send_message(
            embed=level_ranking_embed(interaction.guild, records)
        )

    @client.tree.command(name="ppt", description="Juega Piedra, Papel o Tijera.")
    @app_commands.guild_only()
    async def ppt(interaction: discord.Interaction) -> None:
        """Start a single-player Piedra, Papel o Tijera round."""
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                decorated_ticket_message(
                    "Este comando solo puede utilizarse dentro de un servidor.", "🌿"
                ),
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            embed=ppt_start_embed(),
            view=PptView(interaction.user),
        )

    @client.tree.command(
        name="ppt-stats",
        description="Muestra tus estadísticas de Piedra, Papel o Tijera.",
    )
    @app_commands.guild_only()
    async def ppt_stats(interaction: discord.Interaction) -> None:
        """Show the invoking member's persistent game statistics."""
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                decorated_ticket_message(
                    "Este comando solo puede utilizarse dentro de un servidor.", "🌿"
                ),
                ephemeral=True,
            )
            return
        stats = game_stats_store.get(interaction.guild.id, interaction.user.id)
        await interaction.response.send_message(
            embed=ppt_stats_embed(interaction.user, stats)
        )

    @client.tree.command(
        name="embed",
        description="Publica un embed personalizado en un canal.",
    )
    @app_commands.guild_only()
    @app_commands.rename(
        title="titulo",
        description="descripcion",
        color="color",
        footer="pie",
        author="autor",
        thumbnail_url="miniatura",
        image_url="imagen",
        use_timestamp="marca_tiempo",
        channel="canal",
        button_label="boton",
        button_url="enlace",
    )
    @app_commands.describe(
        title="Título del embed.",
        description="Descripción del embed.",
        color="Color hexadecimal, por ejemplo F6A623.",
        footer="Pie del embed.",
        author="Autor del embed.",
        thumbnail_url="URL de la miniatura.",
        image_url="URL de la imagen grande.",
        use_timestamp="Añade la hora actual al embed.",
        channel="Canal donde se publicará.",
        button_label="Texto opcional para un botón de enlace.",
        button_url="URL del botón de enlace.",
    )
    async def embed_command(
        interaction: discord.Interaction,
        title: str | None = None,
        description: str | None = None,
        color: str | None = None,
        footer: str | None = None,
        author: str | None = None,
        thumbnail_url: str | None = None,
        image_url: str | None = None,
        use_timestamp: bool = False,
        channel: discord.TextChannel | None = None,
        button_label: str | None = None,
        button_url: str | None = None,
    ) -> None:
        """Publish a custom embed for administrators or configured staff."""
        if not await _require_embed_permission(interaction):
            return
        if not any((title, description, footer, author, thumbnail_url, image_url)):
            await interaction.response.send_message(
                decorated_ticket_message(
                    "Debes indicar al menos un contenido para crear el embed.", "🌿"
                ),
                ephemeral=True,
            )
            return
        view, error = _build_link_view(button_label, button_url)
        if error is not None:
            await interaction.response.send_message(
                decorated_ticket_message(error, "🌿"), ephemeral=True
            )
            return
        if not valid_http_url(thumbnail_url) or not valid_http_url(image_url):
            await interaction.response.send_message(
                decorated_ticket_message(
                    "Las imágenes deben usar una URL http o https válida.", "🌿"
                ),
                ephemeral=True,
            )
            return
        try:
            embed = custom_embed(
                title=title,
                description=description,
                color=color,
                footer=footer,
                author=author,
                thumbnail_url=thumbnail_url,
                image_url=image_url,
                use_timestamp=use_timestamp,
            )
        except ValueError as error:
            await interaction.response.send_message(
                decorated_ticket_message(str(error), "🌿"), ephemeral=True
            )
            return

        target = channel or interaction.channel
        if not isinstance(target, discord.TextChannel):
            await interaction.response.send_message(
                decorated_ticket_message(
                    "Elige un canal de texto válido para publicar el embed.", "🌿"
                ),
                ephemeral=True,
            )
            return
        try:
            await target.send(embed=embed, view=view)
        except discord.Forbidden:
            await interaction.response.send_message(
                decorated_ticket_message(
                    "No puedo publicar en ese canal. Revisa mis permisos.", "🛡️"
                ),
                ephemeral=True,
            )
            return
        except discord.HTTPException:
            await interaction.response.send_message(
                decorated_ticket_message(
                    "Discord no pudo publicar el embed. Inténtalo de nuevo.", "🌿"
                ),
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            decorated_ticket_message(
                f"El embed fue publicado correctamente en {target.mention}.", "🪴"
            ),
            ephemeral=True,
        )

    @client.tree.command(
        name="embed-edit",
        description="Edita un embed publicado por Mango Bird.",
    )
    @app_commands.guild_only()
    @app_commands.rename(
        message_id="mensaje_id",
        channel="canal",
        title="titulo",
        description="descripcion",
        color="color",
        footer="pie",
        author="autor",
        thumbnail_url="miniatura",
        image_url="imagen",
        use_timestamp="marca_tiempo",
        button_label="boton",
        button_url="enlace",
    )
    @app_commands.describe(
        message_id="ID del mensaje que contiene el embed.",
        channel="Canal donde está el mensaje.",
        title="Nuevo título.",
        description="Nueva descripción.",
        color="Nuevo color hexadecimal.",
        footer="Nuevo pie.",
        author="Nuevo autor.",
        thumbnail_url="Nueva miniatura.",
        image_url="Nueva imagen.",
        use_timestamp="Conserva o añade la marca de tiempo.",
        button_label="Texto opcional para un botón.",
        button_url="URL opcional del botón.",
    )
    async def embed_edit(
        interaction: discord.Interaction,
        message_id: str,
        channel: discord.TextChannel | None = None,
        title: str | None = None,
        description: str | None = None,
        color: str | None = None,
        footer: str | None = None,
        author: str | None = None,
        thumbnail_url: str | None = None,
        image_url: str | None = None,
        use_timestamp: bool | None = None,
        button_label: str | None = None,
        button_url: str | None = None,
    ) -> None:
        """Edit one bot-authored embed."""
        if not await _require_embed_permission(interaction):
            return
        target = channel or interaction.channel
        if not isinstance(target, discord.TextChannel):
            await interaction.response.send_message(
                decorated_ticket_message(
                    "Elige un canal de texto válido para editar el embed.", "🌿"
                ),
                ephemeral=True,
            )
            return
        try:
            message = await target.fetch_message(int(message_id))
        except ValueError:
            await interaction.response.send_message(
                decorated_ticket_message(
                    "El ID del mensaje debe ser numérico.", "🌿"
                ),
                ephemeral=True,
            )
            return
        except discord.NotFound:
            await interaction.response.send_message(
                decorated_ticket_message("No encontré ese mensaje.", "🌿"),
                ephemeral=True,
            )
            return
        except discord.Forbidden:
            await interaction.response.send_message(
                decorated_ticket_message(
                    "No puedo leer ese canal. Revisa mis permisos.", "🛡️"
                ),
                ephemeral=True,
            )
            return

        if client.user is None or message.author.id != client.user.id or not message.embeds:
            await interaction.response.send_message(
                decorated_ticket_message(
                    "Solo puedo editar embeds publicados por Mango Bird.", "🛡️"
                ),
                ephemeral=True,
            )
            return
        view, error = _build_link_view(button_label, button_url)
        if error is not None:
            await interaction.response.send_message(
                decorated_ticket_message(error, "🌿"), ephemeral=True
            )
            return
        if not valid_http_url(thumbnail_url) or not valid_http_url(image_url):
            await interaction.response.send_message(
                decorated_ticket_message(
                    "Las imágenes deben usar una URL http o https válida.", "🌿"
                ),
                ephemeral=True,
            )
            return
        try:
            edited = custom_embed(
                title=title,
                description=description,
                color=color,
                footer=footer,
                author=author,
                thumbnail_url=thumbnail_url,
                image_url=image_url,
                use_timestamp=use_timestamp,
                existing=message.embeds[0],
            )
            await message.edit(embed=edited, view=view)
        except ValueError as error:
            await interaction.response.send_message(
                decorated_ticket_message(str(error), "🌿"), ephemeral=True
            )
            return
        except discord.Forbidden:
            await interaction.response.send_message(
                decorated_ticket_message(
                    "No puedo editar ese mensaje. Revisa mis permisos.", "🛡️"
                ),
                ephemeral=True,
            )
            return
        except discord.HTTPException:
            await interaction.response.send_message(
                decorated_ticket_message(
                    "Discord no pudo editar el embed. Inténtalo de nuevo.", "🌿"
                ),
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            decorated_ticket_message("El embed fue actualizado correctamente.", "🪴"),
            ephemeral=True,
        )

    mango_group = app_commands.Group(
        name="mango",
        description="Herramientas de moderación de Mango Bird.",
        guild_only=True,
    )

    @mango_group.command(
        name="purge",
        description="Elimina mensajes recientes del canal actual.",
    )
    @app_commands.rename(amount="cantidad")
    @app_commands.describe(
        amount="Cantidad de mensajes a eliminar (entre 1 y 100)."
    )
    async def mango_purge(
        interaction: discord.Interaction,
        amount: int,
    ) -> None:
        """Delete up to 100 messages when the moderator can manage messages."""
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                embed=moderation_error_embed(
                    "Este comando solo puede utilizarse dentro de un servidor."
                ),
                ephemeral=True,
            )
            return
        if not (
            interaction.user.guild_permissions.manage_messages
            or interaction.user.guild_permissions.administrator
        ):
            await interaction.response.send_message(
                embed=moderation_error_embed(
                    "Necesitas el permiso **Gestionar mensajes** para usar Mango Purge."
                ),
                ephemeral=True,
            )
            return
        if not 1 <= amount <= 100:
            await interaction.response.send_message(
                embed=moderation_error_embed(
                    "La cantidad debe estar entre **1 y 100** mensajes."
                ),
                ephemeral=True,
            )
            return
        if not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.send_message(
                embed=moderation_error_embed(
                    "Mango Purge solo funciona en canales de texto."
                ),
                ephemeral=True,
            )
            return
        bot_member = interaction.guild.me
        if bot_member is None or not interaction.channel.permissions_for(
            bot_member
        ).manage_messages:
            await interaction.response.send_message(
                embed=moderation_error_embed(
                    "Necesito el permiso **Gestionar mensajes** en este canal."
                ),
                ephemeral=True,
            )
            return

        await interaction.response.defer()
        try:
            deleted = await interaction.channel.purge(limit=amount)
        except discord.Forbidden:
            await interaction.followup.send(
                embed=moderation_error_embed(
                    "Discord rechazó la limpieza. Revisa mis permisos."
                ),
                ephemeral=True,
            )
            return
        except discord.HTTPException:
            await interaction.followup.send(
                embed=moderation_error_embed(
                    "Discord no pudo eliminar los mensajes. Inténtalo de nuevo."
                ),
                ephemeral=True,
            )
            return

        await interaction.followup.send(
            embed=purge_result_embed(
                len(deleted), interaction.user, interaction.channel
            )
        )

    client.tree.add_command(mango_group)

    async def _require_admin(interaction: discord.Interaction) -> bool:
        """Validate a guild administrator for configuration commands."""
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                decorated_ticket_message(
                    "Este comando solo puede utilizarse dentro de un servidor.", "🌿"
                ),
                ephemeral=True,
            )
            return False
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                decorated_ticket_message(
                    "Solo los administradores pueden cambiar esta configuración.",
                    "🛡️",
                ),
                ephemeral=True,
            )
            return False
        return True

    async def _require_embed_permission(interaction: discord.Interaction) -> bool:
        """Validate administrator or configured staff access."""
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                decorated_ticket_message(
                    "Este comando solo puede utilizarse dentro de un servidor.", "🌿"
                ),
                ephemeral=True,
            )
            return False
        if not _can_manage_staff(interaction.user):
            await interaction.response.send_message(
                decorated_ticket_message(
                    "Solo los administradores o el rol Staff/Support configurado pueden usar este comando.",
                    "🛡️",
                ),
                ephemeral=True,
            )
            return False
        return True

    async def _send_profile(
        interaction: discord.Interaction,
        selected: discord.Member | None,
        kind: str,
    ) -> None:
        """Send a rank or profile response for one server."""
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                decorated_ticket_message(
                    "Este comando solo puede utilizarse dentro de un servidor.", "🌿"
                ),
                ephemeral=True,
            )
            return
        config = community_config_store.get_level_config(interaction.guild.id)
        if not config.enabled:
            await interaction.response.send_message(
                decorated_ticket_message(
                    "El sistema de niveles está desactivado en este servidor. "
                    "Un administrador puede activarlo con `/level-config`.",
                    "🪴",
                ),
                ephemeral=True,
            )
            return
        member = selected or interaction.user
        record = community_config_store.get_level(interaction.guild.id, member.id)
        position = community_config_store.rank_position(
            interaction.guild.id, member.id
        )
        titles = {
            "rank": "🥭﹕𐔌・𝑹𝒂𝒏𝒈𝒐 𝒅𝒆 𝑵𝒊𝒗𝒆𝒍〃・꒱",
            "nivel": "⭐﹕𐔌・𝑵𝒊𝒗𝒆𝒍 𝑨𝒄𝒕𝒖𝒂𝒍〃・꒱",
            "perfil": "🥭﹕𐔌・𝑷𝒆𝒓𝒇𝒊𝒍 𝒅𝒆 𝑵𝒊𝒗𝒆𝒍〃・꒱",
        }
        await interaction.response.send_message(
            embed=level_profile_embed(member, record, position, title=titles[kind])
        )

    return client


def _build_link_view(
    label: str | None, url: str | None
) -> tuple[LinkButtonView | None, str | None]:
    """Validate and build an optional custom-embed link button."""
    if bool(label) != bool(url):
        return None, "Debes indicar el texto y la URL del botón."
    if label and url:
        if not valid_http_url(url):
            return None, "La URL del botón debe usar http o https."
        return LinkButtonView(label[:80], url), None
    return None, None


def run() -> None:
    """Load configuration and start the Discord Gateway connection."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
  
    settings = Settings.from_environment()
    client = build_bot(settings)
    client.run(settings.token, log_handler=None)


if __name__ == "__main__":
    run()
