import { useState, useEffect, useCallback, useRef } from "react";

import { useLocalSettings } from "../settings";

interface NotificationOptions {
  body?: string;
  icon?: string;
  badge?: string;
  tag?: string;
  data?: unknown;
  requireInteraction?: boolean;
  silent?: boolean;
}

export type ShowNotificationResult =
  | "sent"
  | "unsupported"
  | "disabled"
  | "denied"
  | "rate-limited"
  | "failed";

interface UseNotificationReturn {
  permission: NotificationPermission;
  isSupported: boolean;
  requestPermission: () => Promise<NotificationPermission>;
  showNotification: (
    title: string,
    options?: NotificationOptions,
  ) => ShowNotificationResult;
}

export function useNotification(): UseNotificationReturn {
  const [permission, setPermission] =
    useState<NotificationPermission>("default");
  const [isSupported, setIsSupported] = useState(false);

  const lastNotificationTime = useRef<number | null>(null);

  useEffect(() => {
    // Check if browser supports Notification API
    if ("Notification" in window) {
      setIsSupported(true);
      setPermission(Notification.permission);
    }
  }, []);

  const requestPermission =
    useCallback(async (): Promise<NotificationPermission> => {
      if (!isSupported) {
        console.warn("Notification API is not supported in this browser");
        return "denied";
      }

      const result = await Notification.requestPermission();
      setPermission(result);
      return result;
    }, [isSupported]);

  const [settings] = useLocalSettings();

  const showNotification = useCallback(
    (title: string, options?: NotificationOptions): ShowNotificationResult => {
      if (!isSupported) {
        console.warn("Notification API is not supported");
        return "unsupported";
      }

      if (!settings.notification.enabled) {
        console.warn("Notification is disabled");
        return "disabled";
      }

      const currentPermission = Notification.permission;
      if (currentPermission !== permission) {
        setPermission(currentPermission);
      }

      if (currentPermission !== "granted") {
        console.warn("Notification permission not granted");
        return "denied";
      }

      const now = Date.now();
      if (
        lastNotificationTime.current !== null &&
        now - lastNotificationTime.current < 1000
      ) {
        console.warn("Notification sent too soon");
        return "rate-limited";
      }

      let notification: Notification;
      try {
        notification = new Notification(title, options);
      } catch (error) {
        // Chrome for Android exposes the API and grants permission, but only
        // a service worker can create a notification there, so the
        // constructor throws. The chat pages call this from a run's
        // completion callback, where a throw turns the finished run into a
        // stream error.
        console.warn("Notification could not be created:", error);
        return "failed";
      }
      // Only a notification that was created starts the rate limit.
      lastNotificationTime.current = now;

      // Optional: Add event listeners
      notification.onclick = () => {
        window.focus();
        notification.close();
      };

      notification.onerror = (error) => {
        console.error("Notification error:", error);
      };
      return "sent";
    },
    [isSupported, settings.notification.enabled, permission],
  );

  return {
    permission,
    isSupported,
    requestPermission,
    showNotification,
  };
}
