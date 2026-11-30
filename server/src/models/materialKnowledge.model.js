import mongoose from 'mongoose';

const ChunkSchema = new mongoose.Schema(
	{
		chunkId: { type: String, required: true },
		chunkIndex: { type: Number, required: true },
		text: { type: String, required: true },
		searchText: { type: String, default: '' },
		sectionTitle: { type: String, default: '' },
		hasCode: { type: Boolean, default: false },
		hasTable: { type: Boolean, default: false },
		embedding: { type: [Number], default: undefined },
	},
	{ _id: false },
);

const materialKnowledgeSchema = new mongoose.Schema(
	{
		classroomId: {
			type: mongoose.Schema.Types.ObjectId,
			ref: 'Classroom',
			required: true,
			index: true,
		},
		materialId: {
			type: mongoose.Schema.Types.ObjectId,
			required: true,
			index: true,
		},
		originalName: { type: String, required: true },
		fileType: { type: String, default: '' },
		contentHash: { type: String, default: '' },
		embeddingModel: { type: String, default: 'all-MiniLM-L6-v2' },
		extractedMarkdown: { type: String, default: '' },
		chunkCount: { type: Number, default: 0 },
		chunks: { type: [ChunkSchema], default: [] },
	},
	{ timestamps: true },
);

materialKnowledgeSchema.index({ classroomId: 1, materialId: 1 }, { unique: true });

const MaterialKnowledge = mongoose.model('MaterialKnowledge', materialKnowledgeSchema);
export default MaterialKnowledge;
