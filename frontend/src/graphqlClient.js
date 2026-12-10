const PHOTO_FIELDS = `
  id
  url
  filename
  mimeType
  sizeBytes
  caption
  author
  status
  ttlSeconds
  ttlDays
  uploadedAt
  activatedAt
  expiresAt
  remainingSeconds
`;

const FEED_STATE_QUERY = `
  query FeedState {
    feedState {
      queueLength
      serverTime
      currentPhoto {
        ${PHOTO_FIELDS}
      }
    }
  }
`;

const UPLOAD_PHOTO_MUTATION = `
  mutation UploadPhoto($file: Upload!, $caption: String, $author: String, $ttlDays: Int) {
    uploadPhoto(file: $file, caption: $caption, author: $author, ttlDays: $ttlDays) {
      queuePosition
      photo {
        ${PHOTO_FIELDS}
      }
      feed {
        queueLength
        serverTime
        currentPhoto {
          ${PHOTO_FIELDS}
        }
      }
    }
  }
`;

const DISMISS_PHOTO_MUTATION = `
  mutation DismissPhoto($id: ID!) {
    dismissPhoto(id: $id) {
      dismissedId
      feed {
        queueLength
        serverTime
        currentPhoto {
          ${PHOTO_FIELDS}
        }
      }
    }
  }
`;

const ADMIN_SESSION_QUERY = `
  query AdminSession {
    adminSession {
      isAuthenticated
      username
    }
  }
`;

const LOGIN_MUTATION = `
  mutation Login($username: String!, $password: String!) {
    login(username: $username, password: $password) {
      token
      username
      expiresAt
    }
  }
`;

const LOGOUT_MUTATION = `
  mutation Logout {
    logout
  }
`;

const FEED_UPDATED_SUBSCRIPTION = `
  subscription FeedUpdated {
    feedUpdated {
      queueLength
      serverTime
      currentPhoto {
        ${PHOTO_FIELDS}
      }
    }
  }
`;

async function postGraphQL(query, variables = {}) {
  const response = await fetch("/graphql", {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ query, variables }),
  });

  const payload = await response.json();
  if (!response.ok || (payload.errors && payload.errors.length > 0)) {
    const message = payload?.errors?.[0]?.message || `GraphQL request failed (${response.status})`;
    throw new Error(message);
  }
  return payload.data;
}

export async function fetchFeedState() {
  const data = await postGraphQL(FEED_STATE_QUERY);
  return data.feedState;
}

export async function fetchAdminSession() {
  const data = await postGraphQL(ADMIN_SESSION_QUERY);
  return data.adminSession;
}

export async function loginAdmin({ username, password }) {
  const data = await postGraphQL(LOGIN_MUTATION, { username, password });
  return data.login;
}

export async function logoutAdmin() {
  const data = await postGraphQL(LOGOUT_MUTATION);
  return data.logout;
}

export async function uploadPhoto({ file, caption, author, ttlDays }) {
  const operations = JSON.stringify({
    query: UPLOAD_PHOTO_MUTATION,
    variables: {
      file: null,
      caption: caption || null,
      author: author || null,
      ttlDays: ttlDays ?? null,
    },
  });
  const map = JSON.stringify({ "0": ["variables.file"] });

  const formData = new FormData();
  formData.append("operations", operations);
  formData.append("map", map);
  formData.append("0", file);

  const response = await fetch("/graphql", {
    method: "POST",
    credentials: "same-origin",
    body: formData,
  });

  const payload = await response.json();
  if (!response.ok || (payload.errors && payload.errors.length > 0)) {
    const message = payload?.errors?.[0]?.message || `Upload failed (${response.status})`;
    throw new Error(message);
  }
  return payload.data.uploadPhoto;
}

export async function dismissPhoto(id) {
  const data = await postGraphQL(DISMISS_PHOTO_MUTATION, { id });
  return data.dismissPhoto;
}

export function subscribeToFeed({ onData, onStatusChange }) {
  let socket = null;
  let closedByUser = false;
  let reconnectTimer = null;
  let retryDelayMs = 1000;

  function wsUrl() {
    const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    return `${protocol}//${window.location.host}/graphql`;
  }

  function connect() {
    if (closedByUser) return;
    onStatusChange?.("connecting");

    socket = new WebSocket(wsUrl(), "graphql-transport-ws");

    socket.addEventListener("open", () => {
      retryDelayMs = 1000;
      socket.send(JSON.stringify({ type: "connection_init", payload: {} }));
    });

    socket.addEventListener("message", (event) => {
      let msg;
      try {
        msg = JSON.parse(event.data);
      } catch {
        return;
      }

      if (msg.type === "connection_ack") {
        onStatusChange?.("connected");
        socket.send(
          JSON.stringify({
            id: "snaplab-feed",
            type: "subscribe",
            payload: { query: FEED_UPDATED_SUBSCRIPTION },
          })
        );
      } else if (msg.type === "next" && msg.payload?.data?.feedUpdated) {
        onData?.(msg.payload.data.feedUpdated);
      } else if (msg.type === "ping") {
        socket.send(JSON.stringify({ type: "pong" }));
      }
    });

    socket.addEventListener("close", () => {
      if (closedByUser) {
        onStatusChange?.("closed");
        return;
      }
      onStatusChange?.("reconnecting");
      reconnectTimer = window.setTimeout(() => {
        retryDelayMs = Math.min(retryDelayMs * 2, 10000);
        connect();
      }, retryDelayMs);
    });

    socket.addEventListener("error", () => {
      socket?.close();
    });
  }

  connect();

  return () => {
    closedByUser = true;
    if (reconnectTimer !== null) {
      window.clearTimeout(reconnectTimer);
    }
    if (socket && (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING)) {
      if (socket.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ id: "snaplab-feed", type: "complete" }));
      }
      socket.close();
    }
  };
}
