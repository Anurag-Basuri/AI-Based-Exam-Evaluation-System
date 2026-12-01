import { AgentSession } from '../models/agentSession.model.js';
import Classroom from '../models/classroom.model.js';
import Exam from '../models/exam.model.js';
import Question from '../models/question.model.js';
import { ensureClassroomHydrated } from '../services/knowledge.service.js';
import {
	AGENT_SERVICE_URL,
	formatAgentHttpError,
	requestAgentWithRetry,
} from '../utils/agentClient.js';

/**
 * Ensure Python's in-memory session exists (restoring from MongoDB if the agent-service
 * restarted) and verify ChromaDB has vectors for this classroom once Python is awake.
 */
async function ensurePythonSession(session) {
	if (!session) return null;

	let sessionData;
	try {
		const res = await requestAgentWithRetry(
			{
				method: 'get',
				url: `${AGENT_SERVICE_URL}/sessions/${session.sessionId}`,
				timeout: 15000,
			},
			{ maxAttempts: 4, baseDelayMs: 4000, maxDelayMs: 10000, label: 'GetPythonSession' },
		);
		sessionData = res.data;
	} catch (err) {
		if (err.response?.status !== 404) {
			throw err;
		}
		const restoreRes = await requestAgentWithRetry(
			{
				method: 'post',
				url: `${AGENT_SERVICE_URL}/sessions/${session.sessionId}/restore`,
				data: {
					classroom_id: String(session.classroomId),
					teacher_id: String(session.teacherId),
					config: session.config || {},
					draft: Array.isArray(session.draft) ? session.draft : [],
					messages: Array.isArray(session.messages) ? session.messages : [],
					used_doc_ids: Array.isArray(session.usedDocIds) ? session.usedDocIds : [],
					used_chunk_ids: Array.isArray(session.usedChunkIds) ? session.usedChunkIds : [],
				},
				timeout: 20000,
			},
			{ maxAttempts: 4, baseDelayMs: 4000, maxDelayMs: 10000, label: 'RestorePythonSession' },
		);
		sessionData = restoreRes.data;
	}

	const docIds =
		Array.isArray(session.usedDocIds) && session.usedDocIds.length > 0
			? session.usedDocIds
			: session.config?.selectedMaterials || [];

	await ensureClassroomHydrated(session.classroomId, docIds).catch(err => {
		console.warn('[Agent] Post-session hydration warning:', err.message);
	});

	return sessionData;
}

/**
 * Pipe an SSE stream directly to the Express response without buffering delay,
 * while inspecting `complete` events to persist draft & source provenance in MongoDB.
 */
function pipeSseAndPersist(pythonStream, res, sessionId, agentReplyMessage = null) {
	let sseBuffer = '';
	let persistChain = Promise.resolve();

	const inspectBlock = async block => {
		const lines = block.split('\n');
		let eventType = '';
		const dataLines = [];

		for (const line of lines) {
			if (line.startsWith('event:')) {
				eventType = line.slice(6).trim();
			} else if (line.startsWith('data:')) {
				dataLines.push(line.slice(5).trim());
			}
		}

		if (eventType !== 'complete' || dataLines.length === 0) return;

		try {
			const payload = JSON.parse(dataLines.join('\n'));
			const draft = Array.isArray(payload) ? payload : payload.questions || [];
			const usedDocIds = Array.isArray(payload.used_doc_ids) ? payload.used_doc_ids.map(String) : [];
			const usedChunkIds = Array.isArray(payload.used_chunk_ids) ? payload.used_chunk_ids.map(String) : [];

			const updateOp = {
				$set: {
					draft,
					usedDocIds,
					usedChunkIds,
				},
			};
			if (agentReplyMessage) {
				updateOp.$push = {
					messages: { role: 'agent', content: agentReplyMessage },
				};
			}

			await AgentSession.findOneAndUpdate({ sessionId }, updateOp);
		} catch (persistErr) {
			console.warn('[Agent] Failed to persist SSE completion snapshot:', persistErr.message);
		}
	};

	pythonStream.on('data', chunk => {
		res.write(chunk);
		sseBuffer += chunk.toString('utf8').replace(/\r\n/g, '\n');

		const blocks = sseBuffer.split('\n\n');
		sseBuffer = blocks.pop() || '';
		for (const block of blocks) {
			if (block.trim()) {
				persistChain = persistChain.then(() => inspectBlock(block));
			}
		}
	});

	pythonStream.on('end', async () => {
		try {
			if (sseBuffer.trim()) {
				persistChain = persistChain.then(() => inspectBlock(sseBuffer));
			}
			await persistChain;
		} finally {
			if (!res.writableEnded) res.end();
		}
	});

	pythonStream.on('error', err => {
		console.error('[Agent] Upstream SSE stream error:', err.message);
		if (!res.writableEnded) {
			res.end();
		}
	});
}

export const createAgentSession = async (req, res) => {
	try {
		const { classroomId, config } = req.body;
		const teacherId = req.userDoc?._id || req.user?.id;

		if (classroomId) {
			const classroom = await Classroom.findById(classroomId).select('teacher').lean();
			if (!classroom) {
				return res.status(404).json({ success: false, message: 'Classroom not found' });
			}
			if (String(classroom.teacher) !== String(teacherId)) {
				return res.status(403).json({ success: false, message: 'Not authorized for this classroom' });
			}
		}

		// Wake & initialize Python session first (handles Render cold starts and 429 retries)
		const pythonResponse = await requestAgentWithRetry(
			{
				method: 'post',
				url: `${AGENT_SERVICE_URL}/sessions`,
				data: {
					classroom_id: classroomId,
					teacher_id: String(teacherId),
					config: config,
				},
				timeout: 25000,
			},
			{ maxAttempts: 6, baseDelayMs: 6000, maxDelayMs: 10000, label: 'CreateSession' },
		);

		const sessionId = pythonResponse.data.session_id;

		// Hydrate ChromaDB once Python is confirmed awake (avoids wasting 35s on pre-wake timeouts)
		if (classroomId) {
			await ensureClassroomHydrated(classroomId, config?.selectedMaterials || []).catch(err => {
				console.warn('[Agent] Hydration after createSession warning:', err.message);
			});
		}

		await AgentSession.create({
			sessionId,
			teacherId,
			classroomId,
			config,
			status: 'active',
		});

		res.status(201).json({
			success: true,
			data: { sessionId },
		});
	} catch (error) {
		console.error('Create Agent Session Error:', error.message);
		const { status, message } = formatAgentHttpError(error, 'Failed to create agent session');
		res.status(status).json({ success: false, message });
	}
};

// Proxies the SSE stream from Python to the client and persists completed draft to MongoDB
export const streamSession = async (req, res) => {
	const { sessionId } = req.params;
	const teacherId = req.userDoc?._id || req.user?.id;

	try {
		const session = await AgentSession.findOne({ sessionId });
		if (!session) {
			return res.status(404).json({ success: false, message: 'Session not found in DB' });
		}
		if (String(session.teacherId) !== String(teacherId)) {
			return res.status(403).json({ success: false, message: 'Not authorized for this agent session' });
		}

		await ensurePythonSession(session).catch(err => {
			console.warn('[Agent] Session restore before stream warning:', err.message);
		});

		const response = await requestAgentWithRetry(
			{
				method: 'get',
				url: `${AGENT_SERVICE_URL}/sessions/${sessionId}/generate/stream`,
				responseType: 'stream',
				timeout: 120000,
			},
			{ maxAttempts: 3, baseDelayMs: 3000, maxDelayMs: 8000, label: 'StreamGenerate' },
		);

		res.setHeader('Content-Type', 'text/event-stream');
		res.setHeader('Cache-Control', 'no-cache');
		res.setHeader('Connection', 'keep-alive');
		res.flushHeaders?.();

		pipeSseAndPersist(response.data, res, sessionId);
	} catch (error) {
		console.error('Stream Session Error:', error.message);
		const { status, message } = formatAgentHttpError(error, 'Failed to stream agent session');
		res.status(status).json({ success: false, message });
	}
};

export const getSessionState = async (req, res) => {
	const { sessionId } = req.params;
	const teacherId = req.userDoc?._id || req.user?.id;

	try {
		const session = await AgentSession.findOne({ sessionId });
		if (!session) {
			return res.status(404).json({ success: false, message: 'Session not found in DB' });
		}
		if (String(session.teacherId) !== String(teacherId)) {
			return res.status(403).json({ success: false, message: 'Not authorized for this agent session' });
		}

		let draft = Array.isArray(session.draft) ? session.draft : [];
		let usedDocIds = Array.isArray(session.usedDocIds) ? session.usedDocIds : [];

		try {
			const pyData = await ensurePythonSession(session);
			if (pyData) {
				draft = pyData.draft || pyData.questions || draft;
				usedDocIds = pyData.used_doc_ids || usedDocIds;
			}
		} catch (pyErr) {
			console.warn('[Agent] Using MongoDB draft fallback in getSessionState:', pyErr.message);
		}

		res.status(200).json({
			success: true,
			draft,
			messages: session.messages || [],
			usedDocIds,
		});
	} catch (error) {
		console.error('Get Session State Error:', error.message);
		res.status(500).json({ success: false, message: 'Failed to fetch session state' });
	}
};

export const sendMessageToAgent = async (req, res) => {
	const { sessionId } = req.params;
	const { content } = req.body;
	const teacherId = req.userDoc?._id || req.user?.id;

	try {
		const existingSession = await AgentSession.findOne({ sessionId });
		if (!existingSession) {
			return res.status(404).json({ success: false, message: 'Session not found in DB' });
		}
		if (String(existingSession.teacherId) !== String(teacherId)) {
			return res.status(403).json({ success: false, message: 'Not authorized for this agent session' });
		}

		const session = await AgentSession.findOneAndUpdate(
			{ sessionId },
			{ $push: { messages: { role: 'teacher', content } } },
			{ new: false },
		);

		if (session) {
			await ensurePythonSession(session).catch(err => {
				console.warn('[Agent] Session restore before refine warning:', err.message);
			});
		}

		const response = await requestAgentWithRetry(
			{
				method: 'post',
				url: `${AGENT_SERVICE_URL}/sessions/${sessionId}/message`,
				data: { content },
				responseType: 'stream',
				timeout: 120000,
			},
			{ maxAttempts: 3, baseDelayMs: 3000, maxDelayMs: 8000, label: 'RefineSession' },
		);

		res.setHeader('Content-Type', 'text/event-stream');
		res.setHeader('Cache-Control', 'no-cache');
		res.setHeader('Connection', 'keep-alive');
		res.flushHeaders?.();

		pipeSseAndPersist(response.data, res, sessionId, 'Draft updated.');
	} catch (error) {
		console.error('Send Message Error:', error.message);
		const { status, message } = formatAgentHttpError(error, 'Failed to send message to agent');
		res.status(status).json({ success: false, message });
	}
};

export const saveDraftAsExam = async (req, res) => {
	const { sessionId } = req.params;
	const teacherId = req.userDoc?._id || req.user?.id;

	try {
		const session = await AgentSession.findOne({ sessionId });
		if (!session) {
			return res.status(404).json({ success: false, message: 'Session not found in DB' });
		}
		if (String(session.teacherId) !== String(teacherId)) {
			return res.status(403).json({ success: false, message: 'Not authorized for this agent session' });
		}

		let draft = Array.isArray(session.draft) ? session.draft : [];
		let usedDocIds = Array.isArray(session.usedDocIds) ? session.usedDocIds : [];

		try {
			const pyData = await ensurePythonSession(session);
			if (pyData?.draft?.length > 0) {
				draft = pyData.draft;
			}
			if (Array.isArray(pyData?.used_doc_ids) && pyData.used_doc_ids.length > 0) {
				usedDocIds = pyData.used_doc_ids;
			}
		} catch (pyErr) {
			console.warn('[Agent] Using MongoDB draft snapshot for saveDraftAsExam:', pyErr.message);
		}

		if (!draft || draft.length === 0) {
			return res.status(400).json({ success: false, message: 'No draft questions found' });
		}

		const LIMITS = { total: 30, mcq: 30, subjective: 10 };
		const mcqQuestions = draft.filter(q => q.type === 'multiple-choice');
		const subQuestions = draft.filter(q => q.type === 'subjective');

		if (draft.length > LIMITS.total) {
			return res.status(400).json({ success: false, message: `Maximum ${LIMITS.total} questions allowed (got ${draft.length})` });
		}
		if (mcqQuestions.length > LIMITS.mcq) {
			return res.status(400).json({ success: false, message: `Maximum ${LIMITS.mcq} MCQs allowed (got ${mcqQuestions.length})` });
		}
		if (subQuestions.length > LIMITS.subjective) {
			return res.status(400).json({ success: false, message: `Maximum ${LIMITS.subjective} subjective questions allowed (got ${subQuestions.length})` });
		}

		let totalMarks = 0;
		const questionIds = [];
		let newExam = null;

		try {
			for (const q of draft) {
				const marks =
					q.max_marks ||
					q.marks ||
					(q.type === 'multiple-choice'
						? session.config?.marksPerMcq || 1
						: session.config?.marksPerSubjective || 5);
				totalMarks += marks;

				let options = [];
				if (q.type === 'multiple-choice' && Array.isArray(q.options)) {
					options = q.options.map(opt => ({
						text: opt.text || opt.option || opt.label || String(opt),
						isCorrect: !!(opt.isCorrect ?? opt.is_correct ?? opt.correct ?? false),
					}));
					if (!options.some(o => o.isCorrect) && options.length > 0) {
						options[0].isCorrect = true;
					}
				}

				const newQuestion = await Question.create({
					type: q.type,
					text: q.text || q.question || 'Untitled Question',
					max_marks: marks,
					options,
					answer: q.type === 'subjective' ? q.answer || q.model_answer || null : null,
					difficulty: q.difficulty || 'medium',
					tags: Array.isArray(q.tags) ? q.tags : [],
					createdBy: teacherId,
				});
				questionIds.push(newQuestion._id);
			}

			const now = Date.now();
			const startTime = new Date(now + 24 * 60 * 60 * 1000);
			const endTime = new Date(now + 48 * 60 * 60 * 1000);

			const selectedMaterials = Array.isArray(session.config?.selectedMaterials)
				? session.config.selectedMaterials.map(String).filter(Boolean)
				: [];
			const sourceMaterials = usedDocIds.length > 0 ? usedDocIds : selectedMaterials;

			newExam = await Exam.create({
				title: session.config?.title || 'AI Generated Exam',
				description: session.config?.description || 'Generated by Agentic AI',
				createdBy: teacherId,
				duration: session.config?.duration || 60,
				questions: questionIds,
				startTime,
				endTime,
				status: 'draft',
				totalMarks,
				generatedBy: 'ai',
				agentSessionId: sessionId,
				classroomId: session.classroomId || null,
				sourceMaterials,
			});

			await Question.updateMany(
				{ _id: { $in: questionIds } },
				{ $set: { sourceExam: newExam._id } },
			);

			session.status = 'completed';
			session.draft = draft;
			session.usedDocIds = sourceMaterials;
			await session.save();
		} catch (saveErr) {
			if (questionIds.length > 0 && !newExam) {
				await Question.deleteMany({
					_id: { $in: questionIds },
					sourceExam: { $exists: false },
				}).catch(() => {});
			}
			throw saveErr;
		}

		res.status(201).json({
			success: true,
			data: newExam,
		});
	} catch (error) {
		console.error('Save Draft Error:', error.message, error.stack);
		res.status(500).json({
			success: false,
			message: `Failed to save draft as exam: ${error.message}`,
		});
	}
};
