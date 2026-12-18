# Godot 4 Multiplayer Integration Guide (`F:/carss`)

**Backend:** `F:/cargamebackend` (`backend/server.py`)  
**Godot Client (Reference Only):** `F:/carss` (`network/api_client.gd`, `scripts/main.gd`)

---

## 1. Connecting Four Separate Computers

1. Start the backend bound to all interfaces on the host machine:
   ```powershell
   python backend/server.py --host 0.0.0.0 --port 8765
   ```
2. On all 4 computers, configure `ApiClient.base_url` (or server URL setting) to `http://<SERVER_LAN_IP>:8765`.
3. Each player registers/logs in (`POST /auth/register` or `/auth/login`) to obtain their own Bearer `auth_token`.
4. Player 1 creates a race room (`POST /lobby/race/create` with `max_humans: 4`, `track_id`); Players 2–4 join (`POST /lobby/race/join` with `room_id`) and receive fixed `slot_idx` values `0, 1, 2, 3`.
5. Host starts (`POST /lobby/race/start`), all 4 signal scene loaded (`POST /lobby/race/ready`), and all 4 poll `POST /lobby/race/sync`.

---

## 2. Existing Godot Compatibility & Recommended Client Enhancements

The existing `F:/carss/scripts/main.gd` (`_dispatch_http_race_sync`) and `F:/carss/network/api_client.gd` already work with Stage 3's `POST /lobby/race/sync` contract. For optimal 4-player accuracy and bandwidth:
1. **Include `seq` and `client_ts`:** Increment a monotonic integer `seq` and include `Time.get_unix_time_from_system()` as `client_ts` in `snap` so the backend drops out-of-order HTTP responses.
2. **Use `exclude_self: true`:** Pass `"exclude_self": true` in `POST /lobby/race/sync` if the client only needs the other 3 players' states.
3. **Sync `slot_idx` from `room.players`:** Read each player's authoritative `slot_idx` (`0..3`) from `/lobby/race/create` and `/lobby/race/join` rather than array index.
4. **Update `host_ip` Handling:** Do not rely on `GET /lobby/races` for `host_ip` (now redacted unauthenticated); read `host_ip` from the authenticated `/lobby/race/join` response.

---

## 3. Separate Antigravity Prompt for `F:/carss`

```text
Work only inside F:/carss.

Update the Godot 4 multiplayer client to leverage the Stage 3 backend synchronization improvements in F:/cargamebackend:
1. In network/api_client.gd and scripts/main.gd (_dispatch_http_race_sync):
   - Add a monotonic integer `seq` counter (reset per race) and `client_ts` (`Time.get_unix_time_from_system()`) to the `state` dictionary sent to `POST /lobby/race/sync`.
   - Pass `exclude_self: true` when polling `POST /lobby/race/sync` if local car state is already authoritative on the client.
2. Read each player's assigned `slot_idx` (0..3) directly from `room.players[i].slot_idx` returned by `/lobby/race/create` and `/lobby/race/join` rather than assuming array order.
3. Read `host_ip` from the authenticated `/lobby/race/join` response instead of unauthenticated `/lobby/races`.
4. Handle `409` stale-sequence responses gracefully (ignore without disconnecting) and restore remote car visibility when a disconnected slot reconnects (`slot_idx` leaves `disconnected_slots`).
5. Do not modify F:/cargamebackend. Run Godot syntax/headless checks after edits.
```
