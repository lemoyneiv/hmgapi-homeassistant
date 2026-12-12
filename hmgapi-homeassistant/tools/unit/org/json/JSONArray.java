package org.json;

import java.util.ArrayList;
import java.util.List;

public class JSONArray {
    final List<Object> items = new ArrayList<Object>();

    public JSONArray() {}

    public int length() {
        return items.size();
    }

    public JSONArray put(Object value) {
        items.add(value);
        return this;
    }

    public Object opt(int index) {
        return (index >= 0 && index < items.size()) ? items.get(index) : null;
    }

    public JSONObject optJSONObject(int index) {
        Object v = opt(index);
        return v instanceof JSONObject ? (JSONObject) v : null;
    }

    public String optString(int index) {
        Object v = opt(index);
        return v == null || v == JSONObject.NULL ? "" : String.valueOf(v);
    }

    @Override
    public String toString() {
        return toString(0, 0);
    }

    String toString(int indentFactor, int currentIndent) {
        if (items.isEmpty()) return "[]";
        StringBuilder sb = new StringBuilder();
        sb.append('[');
        int nextIndent = currentIndent + indentFactor;
        for (int i = 0; i < items.size(); i++) {
            if (i > 0) sb.append(',');
            if (indentFactor > 0) {
                sb.append('\n');
                for (int s = 0; s < nextIndent; s++) sb.append(' ');
            }
            sb.append(JSONObject.valueToJson(items.get(i), indentFactor, nextIndent));
        }
        if (indentFactor > 0) {
            sb.append('\n');
            for (int s = 0; s < currentIndent; s++) sb.append(' ');
        }
        sb.append(']');
        return sb.toString();
    }
}
