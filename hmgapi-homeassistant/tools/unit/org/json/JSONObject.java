package org.json;

import java.util.LinkedHashMap;
import java.util.Map;

/** Minimal RFC 8259 JSON parser/serializer used solely by desktop JVM unit tests. */
public class JSONObject {
    public static final Object NULL = new Object() {
        @Override
        public String toString() {
            return "null";
        }
    };

    private final Map<String, Object> map = new LinkedHashMap<String, Object>();

    public JSONObject() {}

    public JSONObject(String source) throws JSONException {
        Parser p = new Parser(source);
        Object parsed = p.parseValue();
        p.skipWs();
        if (!(parsed instanceof JSONObject) || p.pos != p.src.length()) {
            throw new JSONException("Expected root JSON object");
        }
        this.map.putAll(((JSONObject) parsed).map);
    }

    public boolean has(String key) {
        return map.containsKey(key) && map.get(key) != NULL;
    }

    public boolean isNull(String key) {
        Object v = map.get(key);
        return v == null || v == NULL;
    }

    public java.util.Iterator<String> keys() {
        return map.keySet().iterator();
    }

    public JSONObject put(String key, Object value) throws JSONException {
        if (key == null) throw new JSONException("Null key");
        if (value == null) {
            map.remove(key);
        } else {
            map.put(key, value);
        }
        return this;
    }

    public JSONObject put(String key, boolean value) throws JSONException {
        return put(key, Boolean.valueOf(value));
    }

    public JSONObject put(String key, int value) throws JSONException {
        return put(key, Integer.valueOf(value));
    }

    public JSONObject put(String key, long value) throws JSONException {
        return put(key, Long.valueOf(value));
    }

    public JSONObject put(String key, double value) throws JSONException {
        return put(key, Double.valueOf(value));
    }

    public Object opt(String key) {
        return map.get(key);
    }

    public String optString(String key) {
        return optString(key, "");
    }

    public String optString(String key, String fallback) {
        Object v = map.get(key);
        return (v == null || v == NULL) ? fallback : String.valueOf(v);
    }

    public boolean optBoolean(String key, boolean fallback) {
        Object v = map.get(key);
        if (v instanceof Boolean) return ((Boolean) v).booleanValue();
        if (v instanceof String) return Boolean.parseBoolean((String) v);
        return fallback;
    }

    public int optInt(String key, int fallback) {
        Object v = map.get(key);
        if (v instanceof Number) return ((Number) v).intValue();
        if (v instanceof String) {
            try {
                return Integer.parseInt((String) v);
            } catch (NumberFormatException ignored) {}
        }
        return fallback;
    }

    public long optLong(String key, long fallback) {
        Object v = map.get(key);
        if (v instanceof Number) return ((Number) v).longValue();
        if (v instanceof String) {
            try {
                return Long.parseLong((String) v);
            } catch (NumberFormatException ignored) {}
        }
        return fallback;
    }

    public double optDouble(String key, double fallback) {
        Object v = map.get(key);
        if (v instanceof Number) return ((Number) v).doubleValue();
        if (v instanceof String) {
            try {
                return Double.parseDouble((String) v);
            } catch (NumberFormatException ignored) {}
        }
        return fallback;
    }

    public JSONObject optJSONObject(String key) {
        Object v = map.get(key);
        return v instanceof JSONObject ? (JSONObject) v : null;
    }

    public JSONArray optJSONArray(String key) {
        Object v = map.get(key);
        return v instanceof JSONArray ? (JSONArray) v : null;
    }

    public static String quote(String s) {
        if (s == null) return "\"\"";
        StringBuilder sb = new StringBuilder(s.length() + 4);
        sb.append('"');
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            switch (c) {
                case '"': sb.append("\\\""); break;
                case '\\': sb.append("\\\\"); break;
                case '\b': sb.append("\\b"); break;
                case '\f': sb.append("\\f"); break;
                case '\n': sb.append("\\n"); break;
                case '\r': sb.append("\\r"); break;
                case '\t': sb.append("\\t"); break;
                default:
                    if (c < 0x20) {
                        sb.append(String.format("\\u%04x", Integer.valueOf(c)));
                    } else {
                        sb.append(c);
                    }
            }
        }
        sb.append('"');
        return sb.toString();
    }

    @Override
    public String toString() {
        return toString(0, 0);
    }

    public String toString(int indentFactor) {
        return toString(indentFactor, 0);
    }

    String toString(int indentFactor, int currentIndent) {
        if (map.isEmpty()) return "{}";
        StringBuilder sb = new StringBuilder();
        sb.append('{');
        int nextIndent = currentIndent + indentFactor;
        boolean first = true;
        for (Map.Entry<String, Object> e : map.entrySet()) {
            if (!first) sb.append(',');
            first = false;
            if (indentFactor > 0) {
                sb.append('\n');
                for (int s = 0; s < nextIndent; s++) sb.append(' ');
            }
            sb.append(quote(e.getKey())).append(indentFactor > 0 ? ": " : ":");
            sb.append(valueToJson(e.getValue(), indentFactor, nextIndent));
        }
        if (indentFactor > 0) {
            sb.append('\n');
            for (int s = 0; s < currentIndent; s++) sb.append(' ');
        }
        sb.append('}');
        return sb.toString();
    }

    static String valueToJson(Object v, int indentFactor, int currentIndent) {
        if (v == null || v == NULL) return "null";
        if (v instanceof Boolean || v instanceof Number) return String.valueOf(v);
        if (v instanceof JSONObject) return ((JSONObject) v).toString(indentFactor, currentIndent);
        if (v instanceof JSONArray) return ((JSONArray) v).toString(indentFactor, currentIndent);
        return quote(String.valueOf(v));
    }

    private static final class Parser {
        final String src;
        int pos = 0;

        Parser(String src) throws JSONException {
            if (src == null) throw new JSONException("Null JSON input");
            this.src = src;
        }

        void skipWs() {
            while (pos < src.length()) {
                char c = src.charAt(pos);
                if (c == ' ' || c == '\t' || c == '\r' || c == '\n') pos++;
                else break;
            }
        }

        Object parseValue() throws JSONException {
            skipWs();
            if (pos >= src.length()) throw new JSONException("Unexpected EOF");
            char c = src.charAt(pos);
            if (c == '{') return parseObject();
            if (c == '[') return parseArray();
            if (c == '"') return parseString();
            if (src.startsWith("true", pos)) { pos += 4; return Boolean.TRUE; }
            if (src.startsWith("false", pos)) { pos += 5; return Boolean.FALSE; }
            if (src.startsWith("null", pos)) { pos += 4; return NULL; }
            return parseNumber();
        }

        JSONObject parseObject() throws JSONException {
            pos++; // '{'
            JSONObject obj = new JSONObject();
            skipWs();
            if (pos < src.length() && src.charAt(pos) == '}') {
                pos++;
                return obj;
            }
            while (true) {
                skipWs();
                if (pos >= src.length() || src.charAt(pos) != '"') {
                    throw new JSONException("Expected key string at " + pos);
                }
                String key = parseString();
                skipWs();
                if (pos >= src.length() || src.charAt(pos) != ':') {
                    throw new JSONException("Expected ':' at " + pos);
                }
                pos++;
                Object val = parseValue();
                obj.map.put(key, val);
                skipWs();
                if (pos >= src.length()) throw new JSONException("Unterminated object");
                char sep = src.charAt(pos++);
                if (sep == '}') return obj;
                if (sep != ',') throw new JSONException("Expected ',' or '}' at " + (pos - 1));
            }
        }

        JSONArray parseArray() throws JSONException {
            pos++; // '['
            JSONArray arr = new JSONArray();
            skipWs();
            if (pos < src.length() && src.charAt(pos) == ']') {
                pos++;
                return arr;
            }
            while (true) {
                arr.put(parseValue());
                skipWs();
                if (pos >= src.length()) throw new JSONException("Unterminated array");
                char sep = src.charAt(pos++);
                if (sep == ']') return arr;
                if (sep != ',') throw new JSONException("Expected ',' or ']' at " + (pos - 1));
            }
        }

        String parseString() throws JSONException {
            pos++; // '"'
            StringBuilder sb = new StringBuilder();
            while (pos < src.length()) {
                char c = src.charAt(pos++);
                if (c == '"') return sb.toString();
                if (c == '\\') {
                    if (pos >= src.length()) throw new JSONException("Bad escape");
                    char e = src.charAt(pos++);
                    switch (e) {
                        case '"': case '\\': case '/': sb.append(e); break;
                        case 'b': sb.append('\b'); break;
                        case 'f': sb.append('\f'); break;
                        case 'n': sb.append('\n'); break;
                        case 'r': sb.append('\r'); break;
                        case 't': sb.append('\t'); break;
                        case 'u':
                            if (pos + 4 > src.length()) throw new JSONException("Bad unicode escape");
                            sb.append((char) Integer.parseInt(src.substring(pos, pos + 4), 16));
                            pos += 4;
                            break;
                        default:
                            throw new JSONException("Invalid escape \\" + e);
                    }
                } else {
                    sb.append(c);
                }
            }
            throw new JSONException("Unterminated string");
        }

        Number parseNumber() throws JSONException {
            int start = pos;
            while (pos < src.length()) {
                char c = src.charAt(pos);
                if ((c >= '0' && c <= '9') || c == '-' || c == '+' || c == '.' || c == 'e' || c == 'E') {
                    pos++;
                } else {
                    break;
                }
            }
            String token = src.substring(start, pos);
            try {
                if (token.indexOf('.') >= 0 || token.indexOf('e') >= 0 || token.indexOf('E') >= 0) {
                    return Double.valueOf(token);
                }
                return Long.valueOf(token);
            } catch (NumberFormatException e) {
                throw new JSONException("Invalid number: " + token, e);
            }
        }
    }
}
