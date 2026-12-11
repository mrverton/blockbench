
import './config.js';

(() => {
  const PLUGIN_ID = 'telegram_png_skin_export';
  const MAX_MODEL_BYTES = 3 * 1024 * 1024;
  const MAX_MODEL_TEXTURES = 9;
  let menu = null;
  let uploadAction = null;
  let modelAction = null;
  let busy = false;

  function notice(message) {
    window.Blockbench?.showQuickMessage?.(message, 4500);
    console.log('[Telegram Export]', message);
  }

  async function send(kind) {
    if (busy) return;

    if (!window.Project) {
      notice('Сначала открой или создай проект');
      return;
    }

    const texture = window.Texture?.selected || window.Texture?.all?.[0];

    if (kind === 'png' && !texture) {
      notice('Сначала открой скин или создай текстуру');
      return;
    }

    const apiBase = String(
      window.BLOCKBENCH_TELEGRAM_API_URL || ''
    ).replace(/\/$/, '');

    if (!/^https:\/\//.test(apiBase)) {
      notice('Не настроен адрес сервера в telegram/config.js');
      return;
    }

    const initData = window.Telegram?.WebApp?.initData;

    if (!initData) {
      notice('Открой Blockbench через ссылку Telegram Mini App');
      return;
    }

    busy = true;

    try {
      let endpoint, payload;

      if (kind === 'png') {
        const imageData = texture.getDataURL();

        if (!imageData.startsWith('data:image/png;base64,')) {
          throw new Error('Не удалось получить PNG-текстуру');
        }

        endpoint = '/api/skins';

        payload = {
          initData,
          filename: `${String(texture.name || 'skin').replace(/\.png$/i, '')}.png`,
          imageData,
        };

      } else {
        const codec = window.Codecs?.project;

        if (!codec || typeof codec.compile !== 'function') {
          throw new Error('Экспорт BBModel недоступен');
        }

        const compiled = codec.compile({
          raw: true,
          bitmaps: true,
          uuids: true
        });

        const modelData = typeof compiled === 'string'
          ? JSON.parse(compiled)
          : compiled;

        if (!modelData || typeof modelData !== 'object' || !modelData.meta) {
          throw new Error('Не удалось создать BBModel');
        }

        const exportedTextures = modelData.textures || [];

        if (!Array.isArray(exportedTextures)) {
          throw new Error('Некорректные текстуры проекта');
        }

        if (exportedTextures.length > MAX_MODEL_TEXTURES) {
          throw new Error('За одну отправку поддерживается до 9 текстур');
        }

        const liveTextures = window.Texture?.all || [];

        if (exportedTextures.length !== liveTextures.length) {
          throw new Error('Не удалось экспортировать все текстуры проекта');
        }

        for (const [index, exported] of exportedTextures.entries()) {
          const live = liveTextures.find(t => t.uuid === exported.uuid);

          let source = live?.getDataURL?.() || exported.source;

          if (
            typeof source !== 'string' ||
            !source.startsWith('data:image/png;base64,')
          ) {
            source = live?.canvas?.toDataURL('image/png');
          }

          if (
            typeof source !== 'string' ||
            !source.startsWith('data:image/png;base64,')
          ) {
            throw new Error(
              `Не удалось получить PNG текстуры ${exported.name || index + 1}`
            );
          }

          exported.source = source;
        }

        if (new Blob([JSON.stringify(modelData)]).size > MAX_MODEL_BYTES) {
          throw new Error('BBModel больше 3 МиБ');
        }

        endpoint = '/api/models';

        payload = {
          initData,
          filename: `${String(window.Project.name || 'model').replace(/\.bbmodel$/i, '')}.bbmodel`,
          modelData,
        };
      }

      const body = JSON.stringify(payload);

      if (new Blob([body]).size > 4 * 1024 * 1024) {
        throw new Error('Файл слишком большой для отправки');
      }

      notice(
        kind === 'png'
          ? 'Отправляю PNG...'
          : 'Отправляю модель и текстуры...'
      );

      const response = await fetch(`${apiBase}${endpoint}`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json'
        },
        body,
      });

      const result = await response.json().catch(() => ({}));

      if (!response.ok || result.ok !== true) {
        throw new Error(
          typeof result.detail === 'string'
            ? result.detail
            : `Ошибка HTTP ${response.status}`
        );
      }

      const label = kind === 'png'
        ? 'PNG'
        : `BBModel + ${result.texture_count ?? 0} PNG`;

      if (result.partial) {
        notice(
          `${label}: доставлено не всем. ${result.delivered_count} из ${result.delivered_count + result.failed_count}`
        );
      } else {
        notice(`${label} отправлен в Telegram!`);
      }

    } catch (error) {
      console.error('[Telegram Export]', error.name);
      notice(`Ошибка отправки: ${error.message}`);

    } finally {
      busy = false;
    }
  }

  function register() {
    if (
      !window.Blockbench?.setup_successful ||
      !window.Plugin ||
      !window.Plugins ||
      !window.MenuBar ||
      !window.BarMenu ||
      !window.Action ||
      !window.Texture
    ) {
      return false;
    }

    if (window.Plugins.registered[PLUGIN_ID]) {
      return true;
    }

    const instance = new window.Plugin(PLUGIN_ID, {
      installed: true
    });

    window.Plugins.registered[PLUGIN_ID] = instance;

    window.Plugin.register(PLUGIN_ID, {
      title: 'Telegram Project Export',
      author: 'Telegram Blockbench',
      description: 'Send PNG skins and BBModel projects to Telegram.',
      version: '2.1.0',
      variant: 'web',

      onload() {
        uploadAction = new window.Action('telegram_send_png', {
          name: 'Отправить PNG-скин в Telegram',
          icon: 'cloud_upload',
          click: () => send('png'),
        });

        modelAction = new window.Action('telegram_send_bbmodel', {
          name: 'Отправить BBModel + текстуры в Telegram',
          icon: 'view_in_ar',
          click: () => send('bbmodel'),
        });

        menu = new window.BarMenu(
          'telegram_send_menu',
          [uploadAction, modelAction],
          {
            name: 'Telegram',
            icon: 'send',
          }
        );

        window.MenuBar.addMenu(menu, 'file');
      },

      onunload() {
        menu?.delete();
        window.MenuBar.update();
        uploadAction?.delete();
        modelAction?.delete();

        menu = uploadAction = modelAction = null;
      },
    });

    return true;
  }

  let attempts = 0;

  const poll = setInterval(() => {
    if (register() || ++attempts > 300) {
      clearInterval(poll);

      if (attempts > 300) {
        console.error('Telegram export plugin failed to initialize');
      }
    }
  }, 100);
})();
