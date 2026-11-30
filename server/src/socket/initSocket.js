import { Server } from 'socket.io';
import jwt from 'jsonwebtoken';
import Classroom from '../models/classroom.model.js';

const buildCors = () => {
	const origins = new Set([
		'http://localhost:5173',
		'http://localhost:3000',
		'https://ai-based-exam-evaluation-system.vercel.app',
	]);
	if (process.env.FRONTEND_URL) origins.add(process.env.FRONTEND_URL.trim());
	const combined = `${process.env.CORS_ORIGINS || ''},${process.env.CORS_ORIGIN || ''}`;
	combined
		.split(',')
		.map(s => s.trim())
		.filter(Boolean)
		.forEach(s => origins.add(s));
	const allowList = [...origins];
	return {
		origin: (origin, callback) => {
			if (!origin || /^http:\/\/localhost:\d+$/.test(origin) || allowList.includes(origin)) {
				return callback(null, true);
			}
			return callback(new Error('Not allowed by Socket.IO CORS'));
		},
		credentials: true,
	};
};

export function initSocket(httpServer, app) {
	const io = new Server(httpServer, {
		cors: buildCors(),
		pingInterval: 20000,
		pingTimeout: 20000,
	});

	// ── Authentication Middleware ────────────────────────────────
	// Verify JWT before allowing connection.
	// Client must pass token via: io(url, { auth: { token: 'Bearer xxx' } })
	io.use((socket, next) => {
		try {
			const raw = socket.handshake.auth?.token || '';
			const token = raw.startsWith('Bearer ') ? raw.slice(7) : raw;

			if (!token) {
				return next(new Error('Authentication required'));
			}

			const decoded = jwt.verify(token, process.env.ACCESS_TOKEN_SECRET);

			// Attach verified user data to socket — no trusting query params
			socket.user = {
				id: decoded.id,
				role: decoded.role,
				username: decoded.username,
			};
			next();
		} catch (err) {
			console.warn('[SOCKET] Auth failed:', err.message);
			next(new Error('Invalid or expired token'));
		}
	});

	// Expose io to app so middleware registered in app.js provides req.io
	app.set('io', io);

	io.on('connection', socket => {
		try {
			const { id: userId, role } = socket.user;

			// Auto-join user to their personal room (for targeted events)
			if (userId) socket.join(String(userId));

			// Teachers join a shared 'teachers' room
			if (role === 'teacher') socket.join('teachers');

			// Allow joining authorized rooms (own userId, matching role room, or enrolled/owned classroom)
			socket.on('join', async room => {
				try {
					if (typeof room !== 'string') return;
					const trimmed = room.trim();
					if (!trimmed) return;
					if (trimmed === String(userId) || (trimmed === 'teachers' && role === 'teacher')) {
						socket.join(trimmed);
						return;
					}
					if (trimmed.startsWith('classroom-')) {
						const clsId = trimmed.slice('classroom-'.length);
						const member = await Classroom.exists({
							_id: clsId,
							$or: [{ teacher: userId }, { students: userId }],
						});
						if (member) socket.join(trimmed);
					}
				} catch {
					// Ignore invalid room join attempts
				}
			});

			socket.on('disconnect', () => {
				// Reserved for future metrics/cleanup
			});
		} catch {
			// Silently handle edge cases
		}
	});

	return io;
}

