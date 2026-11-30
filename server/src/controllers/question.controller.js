import Exam from '../models/exam.model.js';
import Question from '../models/question.model.js';
import { invalidate } from '../services/cache.service.js';
import { asyncHandler } from '../utils/asyncHandler.js';
import { ApiError } from '../utils/ApiError.js';
import { ApiResponse } from '../utils/ApiResponse.js';

const syncExamsTotalsForQuestion = async (questionId, teacherId) => {
	const linkedExams = await Exam.find({ questions: questionId }).select('_id createdBy questions');
	for (const ex of linkedExams) {
		const qs = await Question.find({ _id: { $in: ex.questions } }).select('max_marks').lean();
		ex.totalMarks = qs.reduce((sum, item) => sum + (item.max_marks || 0), 0);
		await ex.save();
		await invalidate(`exam:${ex._id}`);
		if (ex.createdBy) await invalidate(`exam-stats:${ex.createdBy}`);
	}
	if (teacherId) await invalidate(`exam-stats:${teacherId}`);
};

// Create a question (called one by one before exam creation)
const createQuestion = asyncHandler(async (req, res) => {
	const { type, text, remarks, max_marks, options, answer, difficulty, tags } = req.body;
	const teacherId = req.teacher?._id || req.user?.id;

	if (!type || !text || !max_marks) {
		throw ApiError.BadRequest('Type, text, and max_marks are required');
	}

	// Validate options for MCQ
	if (type === 'multiple-choice') {
		if (!Array.isArray(options) || options.length < 2) {
			throw ApiError.BadRequest('Multiple-choice questions must have at least 2 options');
		}
		if (!options.some(opt => opt.isCorrect)) {
			throw ApiError.BadRequest('At least one option must be marked as correct');
		}
	}

	// Subjective answer is now optional
	const question = new Question({
		type,
		text,
		remarks,
		max_marks,
		options,
		answer: type === 'subjective' ? answer || null : undefined,
		createdBy: teacherId,
		difficulty: difficulty || 'medium',
		tags: Array.isArray(tags) ? tags : [],
	});

	await question.save();

	return ApiResponse.success(res, question, 'Question created successfully', 201);
});

// Get all questions uploaded by the teacher with filters/pagination
const getTeacherQuestions = asyncHandler(async (req, res) => {
	const teacherId = req.teacher?._id || req.user?.id;
	const { q, type, limit = 20, page = 1, difficulty, tags } = req.query;

	const filter = { createdBy: teacherId };
	if (type && ['multiple-choice', 'subjective'].includes(String(type))) {
		filter.type = type;
	}
	if (difficulty) {
		filter.difficulty = difficulty;
	}
	if (tags) {
		const tagList = String(tags)
			.split(',')
			.map(t => t.trim())
			.filter(Boolean);
		if (tagList.length > 0) {
			filter.tags = { $in: tagList };
		}
	}
	if (q) {
		filter.$or = [
			{ text: { $regex: String(q), $options: 'i' } },
			{ remarks: { $regex: String(q), $options: 'i' } },
		];
	}

	const lim = Math.max(1, Math.min(100, Number(limit)));
	const skip = (Math.max(1, Number(page)) - 1) * lim;

	const questionsPromise = Question.find(filter)
		.sort({ createdAt: -1 })
		.skip(skip)
		.limit(lim)
		.select('_id type text remarks max_marks options answer difficulty tags createdBy sourceExam createdAt')
		.lean();

	const totalPromise = Question.countDocuments(filter);

	const [questions, total] = await Promise.all([questionsPromise, totalPromise]);

	return ApiResponse.success(
		res,
		{ items: questions, page: Number(page), limit: lim, total },
		'Your questions fetched',
	);
});

// bulk create (basic shape validation)
const createQuestionsBulk = asyncHandler(async (req, res) => {
	const teacherId = req.teacher?._id || req.user?.id;
	const { items } = req.body;

	if (!Array.isArray(items) || items.length === 0) {
		throw ApiError.BadRequest('Provide "items" as non-empty array');
	}
	if (items.length > 200) throw ApiError.BadRequest('Max 200 questions per bulk request');

	const docs = [];
	for (const [idx, it] of items.entries()) {
		const { type, text, remarks, max_marks, options, answer, difficulty, tags } = it || {};
		if (!type || !text || !max_marks) {
			throw ApiError.BadRequest(`Row ${idx + 1}: type, text, max_marks are required`);
		}
		if (type === 'multiple-choice') {
			if (!Array.isArray(options) || options.length < 2) {
				throw ApiError.BadRequest(`Row ${idx + 1}: MCQ requires at least 2 options`);
			}
			if (!options.some(o => o.isCorrect)) {
				throw ApiError.BadRequest(`Row ${idx + 1}: Mark at least one correct option`);
			}
		}
		docs.push({
			type,
			text,
			remarks: remarks || undefined,
			max_marks,
			options,
			answer: type === 'subjective' ? answer || null : undefined,
			createdBy: teacherId,
			difficulty: difficulty || 'medium',
			tags: Array.isArray(tags) ? tags : [],
		});
	}

	const created = await Question.insertMany(docs, { ordered: true });
	return ApiResponse.success(res, { count: created.length }, 'Questions created', 201);
});

// Get a single question by ID
const getQuestionById = asyncHandler(async (req, res) => {
	const questionId = req.params.id;
	if (!questionId || !questionId.match(/^[a-f\d]{24}$/i)) {
		throw ApiError.BadRequest('Invalid question ID');
	}
	const question = await Question.findById(questionId)
		.populate('createdBy', 'fullname email')
		.populate('sourceExam', 'title')
		.lean();

	if (!question) {
		throw ApiError.NotFound('Question not found');
	}
	return ApiResponse.success(res, question, 'Question details fetched');
});

// Update a question
const updateQuestion = asyncHandler(async (req, res) => {
	const questionId = req.params.id;
	const teacherId = req.teacher?._id || req.user?.id;

	if (!questionId || !questionId.match(/^[a-f\d]{24}$/i)) {
		throw ApiError.BadRequest('Invalid question ID');
	}

	const questionDoc = await Question.findById(questionId);
	if (!questionDoc) throw ApiError.NotFound('Question not found');

	// Ownership
	if (String(questionDoc.createdBy) !== String(teacherId)) {
		throw ApiError.Forbidden('Not authorized to update this question');
	}

	// If question is part of a linked exam, check lock
	if (questionDoc.sourceExam) {
		const exam = await Exam.findById(questionDoc.sourceExam).select('status startTime endTime');
		if (exam) {
			const now = new Date();
			const scheduled =
				exam.status === 'active' && exam.startTime && now < new Date(exam.startTime);
			const live =
				exam.status === 'active' &&
				exam.startTime &&
				exam.endTime &&
				now >= new Date(exam.startTime) &&
				now <= new Date(exam.endTime);
			if (live || ['completed', 'cancelled'].includes(exam.status)) {
				throw ApiError.Forbidden(
					'Cannot update a question tied to a live/completed/cancelled exam',
				);
			}
			// Allowed when draft or scheduled (not started)
		}
	}

	// Destructure after auth/locks
	const { type, text, remarks, max_marks, options, answer, difficulty, tags } = req.body || {};

	const nextType = type || questionDoc.type;
	if (nextType === 'multiple-choice') {
		const nextOpts = Array.isArray(options) ? options : questionDoc.options;
		if (!Array.isArray(nextOpts) || nextOpts.length < 2) {
			throw ApiError.BadRequest('Multiple-choice questions must have at least 2 options');
		}
		if (!nextOpts.some(opt => opt.isCorrect)) {
			throw ApiError.BadRequest('At least one option must be marked as correct');
		}
	}

	if (type) questionDoc.type = type;
	if (typeof text === 'string') questionDoc.text = text;
	if (typeof remarks === 'string') questionDoc.remarks = remarks;
	if (max_marks !== undefined) questionDoc.max_marks = max_marks;
	if (Array.isArray(options)) questionDoc.options = options;
	if (difficulty) questionDoc.difficulty = difficulty;
	if (Array.isArray(tags)) questionDoc.tags = tags;
	if (questionDoc.type === 'subjective') {
		questionDoc.options = [];
		if (answer !== undefined) questionDoc.answer = answer || null;
	} else {
		questionDoc.answer = undefined;
	}

	await questionDoc.save();
	await syncExamsTotalsForQuestion(questionId, teacherId);

	return ApiResponse.success(res, questionDoc, 'Question updated successfully');
});

// Delete a question (prevent delete if part of any locked exam)
const deleteQuestion = asyncHandler(async (req, res) => {
	const questionId = req.params.id;
	const teacherId = req.teacher?._id || req.user?.id;

	if (!questionId || !questionId.match(/^[a-f\d]{24}$/i)) {
		throw ApiError.BadRequest('Invalid question ID');
	}
	const questionDoc = await Question.findById(questionId);
	if (!questionDoc) throw ApiError.NotFound('Question not found');

	// Ownership
	if (String(questionDoc.createdBy) !== String(teacherId)) {
		throw ApiError.Forbidden('Not authorized to delete this question');
	}

	const lockedExam = await Exam.findOne({
		$or: [{ _id: questionDoc.sourceExam }, { questions: questionId }],
		status: { $in: ['active', 'completed', 'cancelled'] },
	}).select('_id');
	if (lockedExam) {
		throw ApiError.Forbidden('Cannot delete a question that is part of a locked exam.');
	}

	await Question.findByIdAndDelete(questionId);
	await Exam.updateMany({ questions: questionId }, { $pull: { questions: questionId } });
	await syncExamsTotalsForQuestion(questionId, teacherId);
	return ApiResponse.success(res, { message: 'Question deleted successfully' });
});

export {
	createQuestion,
	getTeacherQuestions,
	createQuestionsBulk,
	getQuestionById,
	updateQuestion,
	deleteQuestion,
};
