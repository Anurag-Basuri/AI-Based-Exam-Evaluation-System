import axios from 'axios';
import { cloudinary } from '../db.js';
import Classroom from '../models/classroom.model.js';
import MaterialKnowledge from '../models/materialKnowledge.model.js';
import { AGENT_SERVICE_URL, requestAgentWithRetry } from '../utils/agentClient.js';

/**
 * Generate a signed Cloudinary download URL for raw study materials when needed.
 */
export function buildSignedEmbedUrl(fileUrl, publicId) {
	let embedUrl = fileUrl;
	try {
		if (fileUrl && fileUrl.includes('cloudinary') && publicId) {
			embedUrl = cloudinary.url(publicId, {
				resource_type: 'raw',
				type: 'upload',
				sign_url: true,
				secure: true,
			});
		}
	} catch (signErr) {
		console.warn('[Embed] Could not generate signed URL, using original URL:', signErr.message);
	}
	return embedUrl;
}

/**
 * Call Python /embed for a single material, update Classroom material metadata,
 * and persist full extracted Markdown, chunks, and embeddings in MaterialKnowledge.
 */
export async function embedAndPersistMaterial(classroomId, material) {
	const embedUrl = buildSignedEmbedUrl(material.fileUrl, material.publicId);

	const response = await axios.post(
		`${AGENT_SERVICE_URL}/embed`,
		{
			classroom_id: String(classroomId),
			doc_id: String(material._id),
			file_url: embedUrl,
			original_name: material.originalName,
		},
		{ timeout: 120000 },
	);

	const data = response.data || {};
	if (data.status !== 'success') {
		await Classroom.updateOne(
			{ 'materials._id': material._id },
			{ $set: { 'materials.$.embeddingStatus': 'failed', 'materials.$.chunkCount': 0 } },
		);
		return { ok: false, reason: data.reason || 'Embedding failed', chunkCount: 0 };
	}

	const normalizedChunks = Array.isArray(data.chunks)
		? data.chunks.map((c, idx) => ({
				chunkId: c.chunk_id || `${material._id}_chunk_${idx}`,
				chunkIndex: Number.isFinite(c.chunk_index) ? c.chunk_index : idx,
				text: c.text || '',
				searchText: c.search_text || c.text || '',
				sectionTitle: c.section_title || '',
				hasCode: !!c.has_code,
				hasTable: !!c.has_table,
				embedding: Array.isArray(c.embedding) ? c.embedding : undefined,
		  }))
		: [];

	const chunkCount = data.chunk_count || normalizedChunks.length || 0;

	await MaterialKnowledge.findOneAndUpdate(
		{ classroomId, materialId: material._id },
		{
			$set: {
				classroomId,
				materialId: material._id,
				originalName: material.originalName,
				fileType: data.file_type || '',
				contentHash: data.content_hash || '',
				embeddingModel: data.embedding_model || 'all-MiniLM-L6-v2',
				extractedMarkdown: data.extracted_markdown || '',
				chunkCount,
				chunks: normalizedChunks,
			},
		},
		{ upsert: true, new: true },
	);

	await Classroom.updateOne(
		{ 'materials._id': material._id },
		{
			$set: {
				'materials.$.embeddingStatus': 'completed',
				'materials.$.chunkCount': chunkCount,
				'materials.$.lastEmbeddedAt': new Date(),
			},
		},
	);

	return { ok: true, chunkCount };
}

/**
 * Fetch persisted MaterialKnowledge documents shaped for Python's /hydrate endpoint.
 */
export async function getKnowledgePayloadForClassroom(classroomId, docIds = []) {
	const filter = { classroomId };
	if (Array.isArray(docIds) && docIds.length > 0) {
		filter.materialId = { $in: docIds };
	}

	const docs = await MaterialKnowledge.find(filter).select('-extractedMarkdown').lean();
	return docs.map(d => ({
		doc_id: String(d.materialId),
		originalName: d.originalName,
		fileType: d.fileType,
		embeddingModel: d.embeddingModel,
		chunks: d.chunks || [],
	}));
}

/**
 * Ensure Python's ChromaDB collection for classroomId contains all requested docIds
 * (or all classroom materials if docIds is empty):
 *   1. Inspect Chroma stats via GET /embed/stats/:classroomId
 *   2. Push any missing docs that exist in MaterialKnowledge via POST /hydrate (fast, no HF calls)
 *   3. Backfill legacy materials that have no MaterialKnowledge record yet via /embed
 */
export async function ensureClassroomHydrated(classroomId, docIds = []) {
	if (!classroomId) return { hydrated: false, indexedDocIds: [] };

	const classroom = await Classroom.findById(classroomId).select('materials').lean();
	if (!classroom || !Array.isArray(classroom.materials) || classroom.materials.length === 0) {
		return { hydrated: false, indexedDocIds: [] };
	}

	const targetMaterials =
		Array.isArray(docIds) && docIds.length > 0
			? classroom.materials.filter(m => docIds.includes(String(m._id)))
			: classroom.materials;

	if (targetMaterials.length === 0) {
		return { hydrated: false, indexedDocIds: [] };
	}

	let presentDocIds = new Set();
	try {
		const statsResp = await requestAgentWithRetry(
			{
				method: 'get',
				url: `${AGENT_SERVICE_URL}/embed/stats/${classroomId}`,
				timeout: 8000,
			},
			{ maxAttempts: 3, baseDelayMs: 2500, maxDelayMs: 8000, label: `EmbedStats(${classroomId})` },
		);
		const existing = statsResp.data?.doc_ids || [];
		presentDocIds = new Set(existing.map(String));
	} catch (err) {
		// Bail out rather than piling POST /hydrate onto a cold-starting or 429-throttled agent;
		// Python's lazy store.ensure_hydrated() will recover if ChromaDB actually has a miss.
		console.warn(`[Hydrate] Could not check vector stats for classroom ${classroomId}: ${err.message}`);
		return { hydrated: false, indexedDocIds: [] };
	}

	const missingIds = targetMaterials
		.map(m => String(m._id))
		.filter(id => !presentDocIds.has(id));

	if (missingIds.length === 0) {
		return { hydrated: true, indexedDocIds: targetMaterials.map(m => String(m._id)) };
	}

	// 1. Hydrate from MongoDB MaterialKnowledge first
	const knowledgeDocs = await getKnowledgePayloadForClassroom(classroomId, missingIds);
	const knownIdSet = new Set(knowledgeDocs.map(d => d.doc_id));

	if (knowledgeDocs.length > 0) {
		try {
			await requestAgentWithRetry(
				{
					method: 'post',
					url: `${AGENT_SERVICE_URL}/hydrate`,
					data: {
						classroom_id: String(classroomId),
						documents: knowledgeDocs,
					},
					timeout: 30000,
				},
				{ maxAttempts: 3, baseDelayMs: 2500, maxDelayMs: 8000, label: `Hydrate(${classroomId})` },
			);
			for (const d of knowledgeDocs) presentDocIds.add(d.doc_id);
			console.log(
				`[Hydrate] Restored ${knowledgeDocs.length} doc(s) from MongoDB into Chroma for classroom ${classroomId}`,
			);
		} catch (err) {
			console.warn(`[Hydrate] Failed to push precomputed chunks for ${classroomId}: ${err.message}`);
		}
	}

	// 2. Backfill legacy materials that pre-dated MaterialKnowledge
	const legacyMaterials = targetMaterials.filter(
		m => !knownIdSet.has(String(m._id)) && !presentDocIds.has(String(m._id)),
	);

	for (const mat of legacyMaterials) {
		try {
			const res = await embedAndPersistMaterial(classroomId, mat);
			if (res.ok) {
				presentDocIds.add(String(mat._id));
				console.log(`[Hydrate] Backfilled legacy material ${mat.originalName} (${res.chunkCount} chunks)`);
			}
		} catch (err) {
			console.warn(`[Hydrate] Backfill failed for ${mat.originalName}: ${err.message}`);
		}
	}

	const indexedDocIds = targetMaterials
		.map(m => String(m._id))
		.filter(id => presentDocIds.has(id));

	return { hydrated: indexedDocIds.length > 0, indexedDocIds };
}
