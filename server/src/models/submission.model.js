import mongoose from 'mongoose';

const answerSchema = new mongoose.Schema(
	{
		question: {
			type: mongoose.Schema.Types.ObjectId,
			ref: 'Question',
			required: true,
		},
		responseText: {
			type: String,
			trim: true,
			maxlength: 3000,
		},
		responseOption: {
			type: mongoose.Schema.Types.ObjectId, // For MCQ option reference
		},
	},
	{ _id: false },
);

const EvaluationMetaSchema = new mongoose.Schema(
	{
		rubric_breakdown: {
			type: Array,
			default: undefined,
		},
		keywords_matched: {
			type: Array,
			default: undefined,
		},
		penalties_applied: {
			type: Array,
			default: undefined,
		},
		evalId: {
			type: String,
		},
		path: {
			type: String,
		},
		strict_mode: {
			type: String,
		},
		provider: {
			type: String,
		},
		used_docs: {
			type: [String],
			default: undefined,
		},
		citations: {
			type: Array,
			default: undefined,
		},
		insufficient_context: {
			type: Boolean,
		},
		truncatedInput: {
			type: Boolean,
		},
		fallback: {
			type: Boolean,
		},
		type: {
			type: String,
		},
		reason: {
			type: String,
		},
		message: {
			type: String,
		},
	},
	{ _id: false },
);

const SingleEvaluationSchema = new mongoose.Schema(
	{
		evaluator: {
			type: String,
			enum: ['ai', 'teacher', 'system'],
			default: 'ai',
		},
		marks: {
			type: Number,
			required: true,
			min: 0,
		},
		remarks: {
			type: String,
			default: '',
		},
		evaluatedAt: {
			type: Date,
			default: Date.now,
		},
		meta: {
			type: EvaluationMetaSchema,
			default: undefined,
		},
	},
	{ _id: false },
);

const EvaluationSchema = new mongoose.Schema(
	{
		question: {
			type: mongoose.Schema.Types.ObjectId,
			ref: 'Question',
			required: true,
		},
		evaluation: {
			type: SingleEvaluationSchema,
			required: true,
		},
	},
	{ _id: false },
);

const submissionSchema = new mongoose.Schema(
	{
		exam: {
			type: mongoose.Schema.Types.ObjectId,
			ref: 'Exam',
			required: true,
			index: true,
		},
		student: {
			type: mongoose.Schema.Types.ObjectId,
			ref: 'User',
			required: true,
		},

		questions: [
			{
				type: mongoose.Schema.Types.ObjectId,
				ref: 'Question',
			},
		],
		answers: [answerSchema],
		// Evaluations: one per question, matches answers
		evaluations: { type: [EvaluationSchema], default: [] },

		markedForReview: {
			type: [mongoose.Schema.Types.ObjectId],
			ref: 'Question',
			default: [],
		},
		violations: {
			type: [
				new mongoose.Schema(
					{
						type: { type: String, required: true },
						at: { type: Date, default: Date.now },
					},
					{ _id: false },
				),
			],
			default: [],
		},
		evaluatedBy: {
			type: mongoose.Schema.Types.ObjectId,
			ref: 'User',
		},
		submissionType: {
			type: String,
			enum: ['manual', 'auto'],
			default: 'manual',
		},

		totalMarks: {
			type: Number,
			min: 0,
			default: 0,
		},
		startedAt: {
			type: Date,
			default: Date.now,
			immutable: true,
		},
		duration: {
			type: Number, // in minutes
			required: true,
		},

		status: {
			type: String,
			enum: ['in-progress', 'submitted', 'evaluating', 'evaluated', 'published'],
			default: 'in-progress',
		},
		submittedAt: {
			type: Date,
		},
		evaluatedAt: {
			type: Date,
		},
		publishedAt: {
			type: Date,
		},
	},
	{
		timestamps: true,
	},
);

// Ensure array fields are arrays and answers are unique by question
submissionSchema.pre('validate', function (next) {
	if (!Array.isArray(this.answers)) this.answers = [];
	if (!Array.isArray(this.evaluations)) this.evaluations = [];

	// De-duplicate answers by question (keep last occurrence)
	const seen = new Set();
	for (let i = this.answers.length - 1; i >= 0; i--) {
		const qid = String(this.answers[i]?.question || '');
		if (!qid) {
			this.answers.splice(i, 1);
			continue;
		}
		if (seen.has(qid)) {
			this.answers.splice(i, 1);
		} else {
			seen.add(qid);
		}
	}

	// De-duplicate evaluations by question (keep last occurrence)
	const seenEval = new Set();
	for (let i = this.evaluations.length - 1; i >= 0; i--) {
		const qid = String(this.evaluations[i]?.question || '');
		if (!qid) {
			this.evaluations.splice(i, 1);
			continue;
		}
		if (seenEval.has(qid)) {
			this.evaluations.splice(i, 1);
		} else {
			seenEval.add(qid);
		}
	}

	next();
});

// Auto submit the answers if the endtime has passed
submissionSchema.pre('save', function (next) {
	if (this.status === 'in-progress') {
		const endTime = new Date(this.startedAt.getTime() + this.duration * 60000);
		if (new Date() >= endTime) {
			this.status = 'submitted';
			this.submittedAt = endTime;
		}
	}
	next();
});

// Auto-calc total marks
submissionSchema.pre('save', function (next) {
	this.totalMarks = (this.evaluations || []).reduce(
		(sum, ev) => sum + (ev.evaluation?.marks || 0),
		0,
	);
	next();
});

// Ensure evaluations correspond to answered questions (handles populated Question docs and raw ObjectIds)
submissionSchema.pre('save', function (next) {
	const extractId = ref => String(ref?._id || ref);
	const answerIds = new Set(this.answers.map(a => extractId(a.question)));
	const invalidEvals = this.evaluations.filter(ev => !answerIds.has(extractId(ev.question)));
	if (invalidEvals.length > 0) {
		return next(new Error('Evaluation found for question without an answer.'));
	}
	next();
});

submissionSchema.index({ exam: 1, student: 1 }, { unique: true });

const Submission = mongoose.model('Submission', submissionSchema);

export default Submission;
