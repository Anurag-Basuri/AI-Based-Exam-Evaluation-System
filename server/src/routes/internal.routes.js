import { Router } from 'express';
import mongoose from 'mongoose';
import { getKnowledgePayloadForClassroom } from '../services/knowledge.service.js';

const router = Router();

/**
 * Simple shared-secret guard for microservice-to-microservice calls.
 * Strictly enforced when INTERNAL_API_KEY is configured in environment variables.
 */
const verifyInternalKey = (req, res, next) => {
	const configuredKey = process.env.INTERNAL_API_KEY;
	if (!configuredKey) {
		return next();
	}
	const providedKey = req.get('x-internal-key') || '';
	if (providedKey !== configuredKey) {
		return res.status(401).json({ success: false, message: 'Unauthorized internal request' });
	}
	return next();
};

// GET /api/internal/knowledge/:classroomId — return persisted chunks & embeddings for Chroma hydration
router.get('/knowledge/:classroomId', verifyInternalKey, async (req, res) => {
	try {
		const { classroomId } = req.params;
		if (!classroomId || !mongoose.Types.ObjectId.isValid(classroomId)) {
			return res.status(400).json({ success: false, message: 'Invalid classroomId' });
		}

		const rawDocIds = String(req.query.docIds || '').trim();
		const docIds = rawDocIds
			? rawDocIds
					.split(',')
					.map(s => s.trim())
					.filter(id => mongoose.Types.ObjectId.isValid(id))
			: [];

		const documents = await getKnowledgePayloadForClassroom(classroomId, docIds);
		return res.status(200).json({
			success: true,
			data: { classroomId, documents },
		});
	} catch (error) {
		console.error('[INTERNAL_KNOWLEDGE] Error:', error.message);
		return res.status(500).json({ success: false, message: 'Failed to load classroom knowledge' });
	}
});

export default router;
