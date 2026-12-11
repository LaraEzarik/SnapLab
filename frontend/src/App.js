import { computed, defineComponent, onMounted, onUnmounted, ref } from "vue";
import {
  dismissPhoto,
  fetchAdminSession,
  fetchFeedState,
  loginAdmin,
  logoutAdmin,
  subscribeToFeed,
  uploadPhoto,
} from "./graphqlClient.js";

const ADMIN_LOGIN_PATHS = new Set(["/admin", "/admin/login"]);

function isAdminLoginPath(pathname = window.location.pathname) {
  const normalized = pathname.replace(/\/+$/, "") || "/";
  return ADMIN_LOGIN_PATHS.has(normalized);
}

export default defineComponent({
  name: "SnaplabApp",
  setup() {
    const feed = ref({
      currentPhoto: null,
      queueLength: 0,
      serverTime: null,
    });
    const adminSession = ref({
      isAuthenticated: false,
      username: null,
    });
    const connectionStatus = ref("connecting");
    const clockOffsetMs = ref(0);
    const nowMs = ref(Date.now());
    const dismissing = ref(false);
    const banner = ref(null);

    // Admin login route state (/admin, /admin/login)
    const isAdminRoute = ref(isAdminLoginPath());
    const authChecked = ref(false);
    const loginUsername = ref("admin");
    const loginPassword = ref("");
    const loggingIn = ref(false);
    const loginError = ref("");

    // Upload modal state
    const showUpload = ref(false);
    const selectedFile = ref(null);
    const previewUrl = ref("");
    const caption = ref("");
    const author = ref("");
    const ttlDays = ref(3);
    const uploading = ref(false);
    const isDragOver = ref(false);
    const uploadError = ref("");

    let unsubscribeFeed = null;
    let tickTimer = null;
    let safetyRefreshTriggeredForId = null;

    const isAdmin = computed(() => Boolean(adminSession.value.isAuthenticated));

    function applyFeedState(nextFeed) {
      if (!nextFeed) return;
      if (nextFeed.serverTime) {
        const parsedServerMs = Date.parse(nextFeed.serverTime);
        if (!Number.isNaN(parsedServerMs)) {
          clockOffsetMs.value = parsedServerMs - Date.now();
        }
      }
      feed.value = nextFeed;
      safetyRefreshTriggeredForId = null;
    }

    const currentPhoto = computed(() => feed.value.currentPhoto);

    const remainingMs = computed(() => {
      const photo = currentPhoto.value;
      if (!photo || !photo.expiresAt) return 0;
      const expiresMs = Date.parse(photo.expiresAt);
      if (Number.isNaN(expiresMs)) return 0;
      const adjustedNow = nowMs.value + clockOffsetMs.value;
      return Math.max(0, expiresMs - adjustedNow);
    });

    const remainingText = computed(() => {
      const totalSeconds = Math.ceil(remainingMs.value / 1000);
      if (totalSeconds >= 86400) {
        const days = Math.floor(totalSeconds / 86400);
        const hours = Math.floor((totalSeconds % 86400) / 3600);
        return hours > 0 ? `${days}d ${hours}h left` : `${days}d left`;
      }
      if (totalSeconds >= 3600) {
        const hours = Math.floor(totalSeconds / 3600);
        const minutes = Math.floor((totalSeconds % 3600) / 60);
        return minutes > 0 ? `${hours}h ${minutes}m left` : `${hours}h left`;
      }
      if (totalSeconds >= 60) {
        const minutes = Math.floor(totalSeconds / 60);
        const seconds = totalSeconds % 60;
        return `${minutes}m ${seconds}s left`;
      }
      return `${totalSeconds}s left`;
    });

    const displayWindowText = computed(() => {
      const photo = currentPhoto.value;
      if (!photo) return "";
      if (photo.ttlSeconds % 86400 === 0) {
        const days = photo.ttlSeconds / 86400;
        return days === 1 ? "1 day display window" : `${days} days display window`;
      }
      if (photo.ttlSeconds >= 3600) {
        const hours = Math.round((photo.ttlSeconds / 3600) * 10) / 10;
        return `${hours}h display window`;
      }
      return `${photo.ttlSeconds}s display window`;
    });

    const progressPercent = computed(() => {
      const photo = currentPhoto.value;
      if (!photo || !photo.ttlSeconds) return 0;
      const totalMs = photo.ttlSeconds * 1000;
      return Math.max(0, Math.min(100, (remainingMs.value / totalMs) * 100));
    });

    async function refreshFeed() {
      try {
        const latest = await fetchFeedState();
        applyFeedState(latest);
      } catch (err) {
        banner.value = { type: "error", text: err.message || "Failed to load feed." };
      }
    }

    async function refreshAdminSession() {
      try {
        adminSession.value = await fetchAdminSession();
      } catch {
        adminSession.value = { isAuthenticated: false, username: null };
      } finally {
        authChecked.value = true;
      }
    }

    function navigateToHome(replace = false) {
      loginPassword.value = "";
      loginError.value = "";
      isAdminRoute.value = false;
      if (window.location.pathname !== "/") {
        if (replace) {
          window.history.replaceState({}, "", "/");
        } else {
          window.history.pushState({}, "", "/");
        }
      }
    }

    function onPopState() {
      isAdminRoute.value = isAdminLoginPath();
      if (!isAdminRoute.value) {
        loginPassword.value = "";
        loginError.value = "";
      } else if (isAdmin.value) {
        navigateToHome(true);
      }
    }

    async function submitLogin() {
      if (loggingIn.value) return;
      loggingIn.value = true;
      loginError.value = "";
      try {
        const session = await loginAdmin({
          username: loginUsername.value.trim(),
          password: loginPassword.value,
        });
        adminSession.value = {
          isAuthenticated: true,
          username: session.username,
        };
        banner.value = { type: "success", text: `Signed in as ${session.username}.` };
        navigateToHome(true);
      } catch (err) {
        loginError.value = err.message || "Sign in failed.";
      } finally {
        loggingIn.value = false;
      }
    }

    async function handleLogout() {
      try {
        await logoutAdmin();
      } finally {
        adminSession.value = { isAuthenticated: false, username: null };
        closeUploadModal();
        banner.value = { type: "success", text: "Signed out." };
      }
    }

    async function handleDismiss() {
      const photo = currentPhoto.value;
      if (!photo || dismissing.value || !isAdmin.value) return;
      dismissing.value = true;
      banner.value = null;
      try {
        const result = await dismissPhoto(photo.id);
        applyFeedState(result.feed);
      } catch (err) {
        banner.value = { type: "error", text: err.message || "Could not dismiss photo." };
      } finally {
        dismissing.value = false;
      }
    }

    function setFile(file) {
      if (previewUrl.value) {
        URL.revokeObjectURL(previewUrl.value);
        previewUrl.value = "";
      }
      selectedFile.value = file || null;
      uploadError.value = "";
      if (file) {
        previewUrl.value = URL.createObjectURL(file);
      }
    }

    function onFileChange(event) {
      const file = event.target.files?.[0];
      if (file) setFile(file);
    }

    function onDrop(event) {
      isDragOver.value = false;
      const file = event.dataTransfer?.files?.[0];
      if (file) setFile(file);
    }

    function openUploadModal() {
      if (!isAdmin.value) return;
      uploadError.value = "";
      showUpload.value = true;
    }

    function closeUploadModal() {
      showUpload.value = false;
      setFile(null);
      caption.value = "";
      author.value = "";
      ttlDays.value = 3;
      uploadError.value = "";
    }

    async function submitUpload() {
      if (!selectedFile.value || uploading.value || !isAdmin.value) return;
      uploading.value = true;
      uploadError.value = "";
      try {
        const result = await uploadPhoto({
          file: selectedFile.value,
          caption: caption.value.trim(),
          author: author.value.trim(),
          ttlDays: Number(ttlDays.value) || 3,
        });
        applyFeedState(result.feed);
        banner.value = {
          type: "success",
          text:
            result.queuePosition === 0
              ? "Photo is live on stage now."
              : `Photo queued at position #${result.queuePosition}.`,
        };
        closeUploadModal();
      } catch (err) {
        uploadError.value = err.message || "Upload failed.";
      } finally {
        uploading.value = false;
      }
    }

    onMounted(async () => {
      window.addEventListener("popstate", onPopState);
      await Promise.all([refreshAdminSession(), refreshFeed()]);
      if (isAdminRoute.value && isAdmin.value) {
        navigateToHome(true);
      }
      unsubscribeFeed = subscribeToFeed({
        onData: (nextFeed) => applyFeedState(nextFeed),
        onStatusChange: (status) => {
          connectionStatus.value = status;
        },
      });

      tickTimer = window.setInterval(() => {
        nowMs.value = Date.now();
        const photo = currentPhoto.value;
        if (
          photo &&
          remainingMs.value === 0 &&
          safetyRefreshTriggeredForId !== photo.id
        ) {
          safetyRefreshTriggeredForId = photo.id;
          window.setTimeout(() => {
            if (currentPhoto.value?.id === photo.id) {
              refreshFeed();
            }
          }, 350);
        }
      }, 1000);
    });

    onUnmounted(() => {
      window.removeEventListener("popstate", onPopState);
      unsubscribeFeed?.();
      if (tickTimer !== null) {
        window.clearInterval(tickTimer);
      }
      if (previewUrl.value) {
        URL.revokeObjectURL(previewUrl.value);
      }
    });

    return {
      feed,
      isAdmin,
      adminSession,
      currentPhoto,
      connectionStatus,
      remainingText,
      displayWindowText,
      progressPercent,
      dismissing,
      isAdminRoute,
      authChecked,
      loginUsername,
      loginPassword,
      loggingIn,
      loginError,
      showUpload,
      selectedFile,
      previewUrl,
      caption,
      author,
      ttlDays,
      uploading,
      isDragOver,
      banner,
      uploadError,
      navigateToHome,
      submitLogin,
      handleLogout,
      handleDismiss,
      onFileChange,
      onDrop,
      openUploadModal,
      closeUploadModal,
      submitUpload,
    };
  },
  template: `
    <div class="app-shell">
      <header class="topbar">
        <div class="brand">
          <h1 class="brand-title">Snaplab</h1>
          <span class="brand-subtitle">One ephemeral photo at a time</span>
        </div>

        <div class="topbar-controls">
          <span class="pill">
            <span class="dot" :class="{ connected: connectionStatus === 'connected' }"></span>
            {{ connectionStatus === 'connected' ? 'Live' : 'Syncing…' }}
          </span>
          <span class="pill">
            Queue: {{ feed.queueLength }}
          </span>

          <template v-if="isAdmin">
            <button class="btn btn-primary" type="button" @click="openUploadModal">
              + Upload Photo
            </button>
            <button class="btn" type="button" @click="handleLogout">
              Sign Out ({{ adminSession.username }})
            </button>
          </template>
        </div>
      </header>

      <div v-if="banner" class="toast" :class="banner.type">
        {{ banner.text }}
      </div>

      <main class="stage">
        <template v-if="isAdminRoute && !isAdmin">
          <form v-if="authChecked" class="modal-card" @submit.prevent="submitLogin">
            <div class="modal-header">
              <h2>Admin Sign In</h2>
            </div>

            <div class="field">
              <label for="admin-username">Username</label>
              <input
                id="admin-username"
                v-model="loginUsername"
                type="text"
                autocomplete="username"
                required
              />
            </div>

            <div class="field">
              <label for="admin-password">Password</label>
              <input
                id="admin-password"
                v-model="loginPassword"
                type="password"
                autocomplete="current-password"
                required
              />
            </div>

            <div v-if="loginError" class="toast error">
              {{ loginError }}
            </div>

            <div class="modal-actions">
              <button class="btn" type="button" @click="navigateToHome(false)">Back to Stage</button>
              <button class="btn btn-primary" type="submit" :disabled="loggingIn">
                {{ loggingIn ? 'Signing in…' : 'Sign In' }}
              </button>
            </div>
          </form>
        </template>

        <transition v-else name="fade" mode="out-in">
          <article v-if="currentPhoto" :key="currentPhoto.id" class="photo-card">
            <div class="photo-frame">
              <img
                class="photo-image"
                :src="currentPhoto.url"
                :alt="currentPhoto.caption || currentPhoto.filename"
              />
              <span class="timer-badge">{{ remainingText }}</span>
            </div>

            <div class="progress-track">
              <div class="progress-fill" :style="{ width: progressPercent + '%' }"></div>
            </div>

            <footer class="photo-meta">
              <div class="meta-text">
                <p class="caption">{{ currentPhoto.caption || currentPhoto.filename }}</p>
                <span class="subline">
                  <template v-if="currentPhoto.author">by {{ currentPhoto.author }} · </template>
                  {{ displayWindowText }}
                </span>
              </div>

              <button
                v-if="isAdmin"
                class="btn"
                type="button"
                :disabled="dismissing"
                @click="handleDismiss"
              >
                {{ dismissing ? 'Advancing…' : 'Next / Dismiss' }}
              </button>
            </footer>
          </article>

          <section v-else key="empty" class="empty-stage">
            <h2>The stage is quiet</h2>
            <p>
              Photos appear here one at a time for a brief window before moving off-stage.
            </p>
            <button v-if="isAdmin" class="btn btn-primary" type="button" @click="openUploadModal">
              Upload First Photo
            </button>
          </section>
        </transition>
      </main>

      <div v-if="showUpload && isAdmin" class="modal-backdrop" @click.self="closeUploadModal">
        <form class="modal-card" @submit.prevent="submitUpload">
          <div class="modal-header">
            <h2>Share an Ephemeral Photo</h2>
            <button class="btn" type="button" @click="closeUploadModal">Close</button>
          </div>

          <label
            class="dropzone"
            :class="{ dragover: isDragOver }"
            @dragover.prevent="isDragOver = true"
            @dragleave.prevent="isDragOver = false"
            @drop.prevent="onDrop"
          >
            <input
              type="file"
              accept="image/jpeg,image/png,image/gif,image/webp"
              hidden
              @change="onFileChange"
            />
            <img v-if="previewUrl" :src="previewUrl" alt="Preview" class="dropzone-preview" />
            <span v-else>Click or drop a JPEG, PNG, GIF, or WebP image here</span>
          </label>

          <div class="field">
            <label for="caption-input">Caption (optional)</label>
            <input
              id="caption-input"
              v-model="caption"
              type="text"
              maxlength="160"
              placeholder="A brief moment…"
            />
          </div>

          <div class="field-row">
            <div class="field">
              <label for="author-input">Author (optional)</label>
              <input
                id="author-input"
                v-model="author"
                type="text"
                maxlength="60"
                placeholder="@handle"
              />
            </div>

            <div class="field">
              <label for="ttl-input">Days</label>
              <input
                id="ttl-input"
                v-model.number="ttlDays"
                type="number"
                min="1"
                max="30"
              />
            </div>
          </div>

          <div v-if="uploadError" class="toast error">
            {{ uploadError }}
          </div>

          <div class="modal-actions">
            <button class="btn" type="button" @click="closeUploadModal">Cancel</button>
            <button
              class="btn btn-primary"
              type="submit"
              :disabled="!selectedFile || uploading"
            >
              {{ uploading ? 'Uploading…' : 'Send to Stage' }}
            </button>
          </div>
        </form>
      </div>
    </div>
  `,
});
