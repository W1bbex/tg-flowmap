function escapeHtml(str) {
  if (str === null || str === undefined) return "";
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#039;");
}

const ICON_SYMBOLS = {
  "power": "⚡", "screenshot": "📷", "sound": "🔊", "sound_mute": "🔇",
  "screen": "🖥", "apps": "🎮", "game": "🎮", "gear": "⚙️", "cpu": "🧠",
  "ram": "💾", "disk": "📁", "network": "🌐", "lock": "🔒", "light": "💡",
  "music": "🎵", "telegram": "✈️", "chrome": "🌐", "terminal": "📟",
  "pc": "💻", "user": "👤", "folder": "📁", "back": "↩", "refresh": "🔄",
  "cross": "❌", "trash": "🗑", "pencil": "✏️", "search": "🔍", "play": "▶️",
  "pause": "⏸️", "fwd10": "⏩", "back10": "⏪", "next": "⏭️", "prev": "⏮️",
  "repeat": "🔁", "heart": "❤️", "headphones": "🎧", "dot": "·", "check": "✔️",
  "clock": "🕒", "chart": "📊", "wifi": "📶", "battery": "🔋", "status_active": "🟢",
  "status_inactive": "❌", "wave": "〰️"
};

function renderEmojiMarkup(dataUrl, altText) {
  const safeSrc = escapeHtml(dataUrl || "");
  if (safeSrc.startsWith("data:video/webm")) {
    return `<video class="tg-premium-emoji" src="${safeSrc}" autoplay loop muted playsinline></video>`;
  }
  if (safeSrc.startsWith("data:application/x-tgsticker")) {
    return `<span class="tg-premium-emoji-fallback" title="${escapeHtml(altText || 'TGS')}">✨</span>`;
  }
  return `<img class="tg-premium-emoji" src="${safeSrc}" alt="${escapeHtml(altText || 'emoji')}" />`;
}

function formatMessageText(text) {
  if (!text) return "";
  let res = String(text);
  // Temporarily stash Telegram premium emojis
  if (rawData.custom_emojis) {
    res = res.replace(/<tg-emoji[^>]*emoji-id=['"](\d+)['"][^>]*>.*?<\/tg-emoji>/gi, (match, id) => {
      if (rawData.custom_emojis[id]) {
        return `__TG_EMOJI_${id}__`;
      }
      return match;
    });
  }
  // Escape raw HTML entities to eliminate Stored DOM XSS
  res = escapeHtml(res);
  // Whitelist safe Telegram markdown/HTML formatting tags
  res = res
    .replace(/&lt;(\/)?(b|i|code|pre|s|u|tg-spoiler)&gt;/gi, '<$1$2>')
    .replace(/&lt;a\s+href=(&quot;|&#039;)(https?:\/\/(?:(?!\1)[^>])+?)\1&gt;(.*?)&lt;\/a&gt;/gi, '<a href="$2" target="_blank" rel="noopener">$3</a>');
  // Restore cached Telegram premium emojis with verified data URIs
  if (rawData.custom_emojis) {
    res = res.replace(/__TG_EMOJI_(\d+)__/g, (match, id) => {
      return renderEmojiMarkup(rawData.custom_emojis[id] || "", "emoji");
    });
  }
  return res;
}

function getButtonColorClass(btn) {
  if (btn.style) return `style-${btn.style.toLowerCase()}`;
  const tLow = (btn.text || "").toLowerCase();
  if (tLow.includes("питание") || tLow.includes("включить") || tLow.includes("разблокировать")) return "style-success";
  if (tLow.includes("выключить") || tLow.includes("отмена") || tLow.includes("удалить")) return "style-danger";
  if (tLow.includes("скриншот") || tLow.includes("программы") || tLow.includes("звук") || tLow.includes("настройки")) return "style-primary";
  return "";
}

function getButtonHexColor(btn) {
  const cls = getButtonColorClass(btn);
  if (cls === "style-success") return "#31b545";
  if (cls === "style-danger") return "#df3f40";
  if (cls === "style-primary") return "#2ea6ff";
  return "#38bdf8";
}
