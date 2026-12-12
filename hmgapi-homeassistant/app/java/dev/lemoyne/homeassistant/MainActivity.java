package dev.lemoyne.homeassistant;

import android.app.Activity;
import android.content.Intent;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.os.Bundle;
import android.text.TextUtils;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import hmgapi.client.HmgApi;

import org.json.JSONObject;

import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.List;
import java.util.Locale;

/**
 * Clean, glove-friendly Gen5W landscape status &amp; Home Assistant Quick-Actions dashboard.
 */
public final class MainActivity extends Activity implements HaService.UiListener {

    private static final int BG_DARK    = 0xFF0A0F16;
    private static final int CARD_BG    = 0xFF131C27;
    private static final int CARD_LINE  = 0xFF233246;
    private static final int HA_CYAN    = 0xFF18BCF2;
    private static final int GREEN_OK   = 0xFF22C55E;
    private static final int AMBER_WARN = 0xFFF59E0B;
    private static final int TEXT_MAIN  = 0xFFF1F5F9;
    private static final int TEXT_SUB   = 0xFF94A3B8;

    private TextView badgeView;
    private TextView subtitleView;
    private TextView metricsView;
    private TextView statusLineView;
    private TextView valetBtn;
    private LinearLayout quickActionsRow;
    private TextView quickActionsHint;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        startService(new Intent(this, HaService.class));
        setContentView(buildRootLayout());
    }

    @Override
    protected void onResume() {
        super.onResume();
        HaService.addUiListener(this);
    }

    @Override
    protected void onPause() {
        HaService.removeUiListener(this);
        super.onPause();
    }

    @Override
    public void onUiStateChanged(final HaService.UiState st) {
        runOnUiThread(new Runnable() {
            @Override
            public void run() {
                renderState(st);
            }
        });
    }

    private View buildRootLayout() {
        ScrollView scroll = new ScrollView(this);
        scroll.setBackgroundColor(BG_DARK);
        scroll.setFillViewport(true);

        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        int pad = dp(24);
        root.setPadding(pad, dp(18), pad, dp(18));
        scroll.addView(root, new ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        // Top header row
        LinearLayout header = new LinearLayout(this);
        header.setOrientation(LinearLayout.HORIZONTAL);
        header.setGravity(Gravity.CENTER_VERTICAL);
        root.addView(header);

        LinearLayout titleCol = new LinearLayout(this);
        titleCol.setOrientation(LinearLayout.VERTICAL);
        header.addView(titleCol, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));

        TextView title = new TextView(this);
        title.setText("Home Assistant Bridge");
        title.setTextColor(TEXT_MAIN);
        title.setTextSize(TypedValue.COMPLEX_UNIT_SP, 26);
        title.setTypeface(Typeface.DEFAULT_BOLD);
        titleCol.addView(title);

        subtitleView = new TextView(this);
        subtitleView.setTextColor(TEXT_SUB);
        subtitleView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 15);
        titleCol.addView(subtitleView);

        badgeView = new TextView(this);
        badgeView.setPadding(dp(16), dp(8), dp(16), dp(8));
        badgeView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 15);
        badgeView.setTypeface(Typeface.DEFAULT_BOLD);
        header.addView(badgeView);

        TextView closeBtn = makeButton("Close", CARD_BG, CARD_LINE, TEXT_MAIN);
        LinearLayout.LayoutParams closeLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        closeLp.leftMargin = dp(12);
        closeBtn.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                finish();
            }
        });
        header.addView(closeBtn, closeLp);

        // Status & Metrics Card
        LinearLayout card = new LinearLayout(this);
        card.setOrientation(LinearLayout.VERTICAL);
        card.setBackground(roundedBox(CARD_BG, CARD_LINE, dp(12)));
        card.setPadding(dp(20), dp(16), dp(20), dp(16));
        LinearLayout.LayoutParams cardLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        cardLp.topMargin = dp(16);
        root.addView(card, cardLp);

        metricsView = new TextView(this);
        metricsView.setTextColor(TEXT_MAIN);
        metricsView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 18);
        metricsView.setTypeface(Typeface.MONOSPACE);
        card.addView(metricsView);

        statusLineView = new TextView(this);
        statusLineView.setTextColor(TEXT_SUB);
        statusLineView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 15);
        statusLineView.setPadding(0, dp(8), 0, 0);
        card.addView(statusLineView);

        // Primary Vehicle / Sync Controls Row
        LinearLayout controls = new LinearLayout(this);
        controls.setOrientation(LinearLayout.HORIZONTAL);
        LinearLayout.LayoutParams ctrlLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        ctrlLp.topMargin = dp(16);
        root.addView(controls, ctrlLp);

        TextView syncBtn = makeButton("Sync Now", 0xFF0E3A53, HA_CYAN, Color.WHITE);
        syncBtn.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                startService(new Intent(MainActivity.this, HaService.class).setAction(HaService.ACTION_SYNC_NOW));
            }
        });
        controls.addView(syncBtn, weightedParam(0));

        TextView keepBtn = makeButton("Keep Awake +30m", CARD_BG, CARD_LINE, TEXT_MAIN);
        keepBtn.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                startService(new Intent(MainActivity.this, HaService.class).setAction(HaService.ACTION_KEEP_AWAKE));
            }
        });
        controls.addView(keepBtn, weightedParam(dp(12)));

        TextView sleepBtn = makeButton("Allow Sleep", CARD_BG, CARD_LINE, TEXT_MAIN);
        sleepBtn.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                startService(new Intent(MainActivity.this, HaService.class).setAction(HaService.ACTION_SLEEP_NOW));
            }
        });
        controls.addView(sleepBtn, weightedParam(dp(12)));

        valetBtn = makeButton("Valet Pause: Off", CARD_BG, CARD_LINE, TEXT_MAIN);
        valetBtn.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                toggleValetPauseAsync();
            }
        });
        controls.addView(valetBtn, weightedParam(dp(12)));

        // Home Assistant Quick Actions Card (2-4 allowlisted smart-home tiles, e.g. Garage Door)
        LinearLayout qaCard = new LinearLayout(this);
        qaCard.setOrientation(LinearLayout.VERTICAL);
        qaCard.setBackground(roundedBox(CARD_BG, CARD_LINE, dp(12)));
        qaCard.setPadding(dp(20), dp(14), dp(20), dp(16));
        LinearLayout.LayoutParams qaLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        qaLp.topMargin = dp(16);
        root.addView(qaCard, qaLp);

        TextView qaTitle = new TextView(this);
        qaTitle.setText("Home Assistant Quick Actions");
        qaTitle.setTextColor(HA_CYAN);
        qaTitle.setTextSize(TypedValue.COMPLEX_UNIT_SP, 16);
        qaTitle.setTypeface(Typeface.DEFAULT_BOLD);
        qaCard.addView(qaTitle);

        quickActionsHint = new TextView(this);
        quickActionsHint.setTextColor(TEXT_SUB);
        quickActionsHint.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        quickActionsHint.setPadding(0, dp(4), 0, dp(8));
        qaCard.addView(quickActionsHint);

        quickActionsRow = new LinearLayout(this);
        quickActionsRow.setOrientation(LinearLayout.HORIZONTAL);
        qaCard.addView(quickActionsRow, new ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        return scroll;
    }

    private void renderState(HaService.UiState st) {
        if (st == null) return;
        String endpointInfo = st.configured ? (st.vehicleName + "  •  " + st.haUrl) : "Unconfigured — pair from Home Assistant";
        subtitleView.setText(endpointInfo);

        if (st.wsConnected) {
            badgeView.setText("CONNECTED");
            badgeView.setTextColor(Color.WHITE);
            badgeView.setBackground(roundedBox(0xFF14532D, GREEN_OK, dp(20)));
        } else if (st.wifiUp) {
            badgeView.setText("HOME WI-FI UP");
            badgeView.setTextColor(Color.WHITE);
            badgeView.setBackground(roundedBox(0xFF422006, AMBER_WARN, dp(20)));
        } else {
            badgeView.setText("AWAY / RECORDING");
            badgeView.setTextColor(TEXT_SUB);
            badgeView.setBackground(roundedBox(CARD_BG, CARD_LINE, dp(20)));
        }

        String wifiStr = st.wifiUp ? (st.wifiIp + " (" + st.wifiRssi + " dBm)") : "Disconnected";
        String adbStr = st.adbActive ? st.adbEndpoint : "Closed";
        String hvStr = st.hvSoc >= 0 ? (st.hvSoc + "%") : "--";
        String s12Str = st.soc12v >= 0 ? (st.soc12v + "%") : "--";
        String syncStr = st.lastSyncWallMs > 0
                ? new SimpleDateFormat("HH:mm:ss", Locale.US).format(new Date(st.lastSyncWallMs))
                : "Never";

        metricsView.setText(
                "Home Wi-Fi: " + wifiStr
                + "   |   Wireless ADB: " + adbStr
                + "\nHV Battery: " + hvStr
                + "   |   12V Aux: " + s12Str
                + "   |   Spooled Logs: " + st.spoolCount
                + "   |   Last Sync: " + syncStr
                + (st.pwrKeepHeld ? "   |   [Stay-Awake Active]" : ""));

        statusLineView.setText(st.statusLine);

        valetBtn.setText(st.valetPaused ? "Valet Pause: ON" : "Valet Pause: Off");
        valetBtn.setBackground(roundedBox(
                st.valetPaused ? 0xFF451A03 : CARD_BG,
                st.valetPaused ? AMBER_WARN : CARD_LINE,
                dp(10)));

        renderQuickActions(st.quickActions, st.wifiUp && st.configured);
    }

    private void renderQuickActions(List<HaConfig.QuickAction> actions, boolean enabled) {
        quickActionsRow.removeAllViews();
        if (actions == null || actions.isEmpty()) {
            quickActionsHint.setVisibility(View.VISIBLE);
            quickActionsHint.setText("Pin 2–4 Home Assistant entities or scripts (e.g. Garage Door, Driveway Lights) in Home Assistant → Gen5W Options to trigger them right from this screen or by holding CONNECT.");
            return;
        }
        quickActionsHint.setVisibility(enabled ? View.GONE : View.VISIBLE);
        if (!enabled) {
            quickActionsHint.setText("Quick actions become active automatically as soon as Home Wi-Fi connects.");
        }
        for (int i = 0; i < actions.size(); i++) {
            final HaConfig.QuickAction qa = actions.get(i);
            String label = qa.subtitle.isEmpty() ? qa.label : (qa.label + "\n" + qa.subtitle);
            TextView tile = makeButton(
                    label,
                    enabled ? 0xFF0E293D : CARD_BG,
                    enabled ? HA_CYAN : CARD_LINE,
                    enabled ? TEXT_MAIN : TEXT_SUB);
            tile.setEnabled(enabled);
            tile.setMinHeight(dp(64));
            tile.setOnClickListener(new View.OnClickListener() {
                @Override
                public void onClick(View v) {
                    Intent svc = new Intent(MainActivity.this, HaService.class)
                            .setAction(HaService.ACTION_QUICK_ACTION)
                            .putExtra(HaService.EXTRA_ACTION_ID, qa.id);
                    startService(svc);
                }
            });
            quickActionsRow.addView(tile, weightedParam(i == 0 ? 0 : dp(12)));
        }
    }

    private void toggleValetPauseAsync() {
        Thread t = new Thread("HmgHaValetToggle") {
            @Override
            public void run() {
                try {
                    HmgApi api = HmgApi.connect().timeout(2000);
                    if (api.available()) {
                        JSONObject cur = api.settings();
                        boolean next = !(cur != null && cur.optBoolean("valet_pause", false));
                        JSONObject upd = cur != null ? new JSONObject(cur.toString()) : new JSONObject();
                        upd.put("valet_pause", next);
                        api.saveSettings(upd);
                        HmgApi.toast(getApplicationContext(),
                                next ? "Home Assistant: Valet Pause enabled" : "Home Assistant: Valet Pause off");
                    }
                } catch (Throwable ignored) {}
            }
        };
        t.setDaemon(true);
        t.start();
    }

    private TextView makeButton(String text, int bg, int stroke, int fg) {
        TextView tv = new TextView(this);
        tv.setText(text);
        tv.setTextColor(fg);
        tv.setTextSize(TypedValue.COMPLEX_UNIT_SP, 16);
        tv.setTypeface(Typeface.DEFAULT_BOLD);
        tv.setGravity(Gravity.CENTER);
        tv.setMaxLines(2);
        tv.setEllipsize(TextUtils.TruncateAt.END);
        tv.setPadding(dp(18), dp(14), dp(18), dp(14));
        tv.setBackground(roundedBox(bg, stroke, dp(10)));
        tv.setClickable(true);
        return tv;
    }

    private LinearLayout.LayoutParams weightedParam(int leftMarginPx) {
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f);
        lp.leftMargin = leftMarginPx;
        return lp;
    }

    private GradientDrawable roundedBox(int fill, int stroke, int radiusPx) {
        GradientDrawable gd = new GradientDrawable();
        gd.setColor(fill);
        gd.setCornerRadius(radiusPx);
        gd.setStroke(dp(1), stroke);
        return gd;
    }

    private int dp(int v) {
        return Math.round(TypedValue.applyDimension(
                TypedValue.COMPLEX_UNIT_DIP, v, getResources().getDisplayMetrics()));
    }
}
