package dev.lemoyne.homeassistant;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;

import hmgapi.client.HmgApi;

/**
 * Starts {@link HaService} on boot, live APK upgrade ({@code MY_PACKAGE_REPLACED}), mod settings
 * updates, USB folder mounts, and physical {@code CONNECT} button holds.
 */
public final class HaReceiver extends BroadcastReceiver {

    @Override
    public void onReceive(final Context context, final Intent intent) {
        if (context == null) return;
        final String action = intent != null ? intent.getAction() : "";
        final boolean usbMounted = intent != null
                && HmgApi.ACTION_USB_FOLDER.equals(action)
                && intent.getBooleanExtra(HmgApi.EXTRA_MOUNTED, true);

        final PendingResult pending = goAsync();
        Thread t = new Thread("HmgHaReceiver") {
            @Override
            public void run() {
                try {
                    HmgApi api = HmgApi.connect().timeout(2000);
                    if (!api.available() || api.mod() != null) {
                        Intent svc = new Intent(context, HaService.class);
                        if (usbMounted) {
                            svc.setAction(HaService.ACTION_USB_CHECK);
                        } else if (HaService.ACTION_SYNC_NOW.equals(action)
                                || HaService.ACTION_CONNECT_HOLD.equals(action)) {
                            svc.setAction(action);
                        }
                        context.startService(svc);
                    }
                } catch (Throwable ignored) {
                } finally {
                    try { pending.finish(); } catch (Throwable ignored) {}
                }
            }
        };
        t.setDaemon(true);
        t.start();
    }
}
