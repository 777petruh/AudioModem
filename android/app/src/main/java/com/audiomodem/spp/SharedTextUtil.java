package com.audiomodem.spp;

import java.util.regex.Pattern;

/**
 * Очистка текста, полученного через «Поделиться»: убирает ссылки (URL), оставляя только текст.
 * Браузеры и многие приложения добавляют ссылку в EXTRA_TEXT рядом с заголовком/текстом.
 */
public final class SharedTextUtil {
    /** Ссылки со схемой: http://, https://, ftp://, www. */
    private static final Pattern SCHEME_URL =
            Pattern.compile("(?iu)(?:https?://|ftp://|www\\.)\\S+");
    /** Домены с путём без схемы: example.com/page, youtu.be/xxx, сайт.рф/... */
    private static final Pattern DOMAIN_URL =
            Pattern.compile("(?iu)(?<![\\w@.-])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\\.)+(?:[a-z]{2,}|рф)/\\S*");

    private SharedTextUtil() {}

    /** Убрать ссылки из текста; пустые строки после чистки удаляются. */
    public static String stripLinks(String text) {
        if (text == null) return "";
        String s = SCHEME_URL.matcher(text).replaceAll(" ");
        s = DOMAIN_URL.matcher(s).replaceAll(" ");
        String[] lines = s.split("\\r?\\n");
        StringBuilder sb = new StringBuilder();
        for (String line : lines) {
            String t = line.trim();
            if (t.isEmpty()) continue;
            if (sb.length() > 0) sb.append('\n');
            sb.append(t);
        }
        return sb.toString().trim();
    }
}
