package com.audiomodem.spp;

import android.content.Context;
import android.content.SharedPreferences;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.List;

/** Сохранение списка известных устройств (имя + MAC) в SharedPreferences. */
public final class DeviceStore {

    public static final class Entry {
        public final String name;
        public final String address;

        public Entry(String name, String address) {
            this.name = name;
            this.address = address;
        }
    }

    private static final String KEY = "devices";

    private DeviceStore() {}

    public static List<Entry> load(Context ctx) {
        List<Entry> result = new ArrayList<>();
        SharedPreferences sp = ctx.getSharedPreferences("modem", Context.MODE_PRIVATE);
        String raw = sp.getString(KEY, "[]");
        try {
            JSONArray arr = new JSONArray(raw);
            for (int i = 0; i < arr.length(); i++) {
                JSONObject o = arr.getJSONObject(i);
                String name = o.optString("name", "");
                String addr = o.optString("address", "");
                if (!addr.isEmpty()) result.add(new Entry(name, addr));
            }
        } catch (JSONException ignored) {
        }
        return result;
    }

    public static void save(Context ctx, List<Entry> entries) {
        JSONArray arr = new JSONArray();
        for (Entry e : entries) {
            try {
                JSONObject o = new JSONObject();
                o.put("name", e.name);
                o.put("address", e.address);
                arr.put(o);
            } catch (JSONException ignored) {
            }
        }
        ctx.getSharedPreferences("modem", Context.MODE_PRIVATE)
                .edit().putString(KEY, arr.toString()).apply();
    }
}
