function escapeHtml(str) {
  if (str === null || str === undefined) return "";
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#039;");
}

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
  const s = btn && btn.style ? String(btn.style).trim().toLowerCase() : "";
  if (s === "primary" || s === "success" || s === "danger") {
    return `style-${s}`;
  }
  return "";
}
