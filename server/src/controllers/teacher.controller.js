import mongoose from 'mongoose';
import User from '../models/user.model.js';
import Exam from '../models/exam.model.js';
import Classroom from '../models/classroom.model.js';
import Issue from '../models/issue.model.js';
import Submission from '../models/submission.model.js';
import { asyncHandler } from '../utils/asyncHandler.js';
import { ApiError } from '../utils/ApiError.js';
import { ApiResponse } from '../utils/ApiResponse.js';
import { generateCSV, sendCSVDowload } from '../services/export.service.js';
import * as AuthService from '../services/auth.service.js';

// Update Profile
const updateTeacher = asyncHandler(async (req, res) => {
	const teacherId = req.userDoc?._id || req.user?.id;

	// Explicitly build update object to support partial updates
	const updateData = {};
	const allowedFields = ['username', 'fullname', 'email', 'phonenumber', 'gender', 'department', 'address'];

	allowedFields.forEach(field => {
		if (req.body[field] !== undefined) {
			updateData[field] = req.body[field];
		}
	});

	const updatedTeacher = await User.findByIdAndUpdate(teacherId, updateData, {
		new: true,
		runValidators: true,
	}).select('-password -refreshToken -resetPasswordToken -resetPasswordExpires');

	if (!updatedTeacher) {
		throw ApiError.NotFound('Teacher not found');
	}

	return ApiResponse.success(res, updatedTeacher, 'Profile updated successfully');
});

// Change Password
const changePassword = asyncHandler(async (req, res) => {
	const teacherId = req.userDoc?._id || req.user?.id;
	const { currentPassword, newPassword, confirmNewPassword } = req.body;

	if (confirmNewPassword !== undefined && newPassword !== confirmNewPassword) {
		throw ApiError.BadRequest('New password and confirmation do not match');
	}

	if (newPassword === currentPassword) {
		throw ApiError.BadRequest('New password must be different from current password');
	}

	const result = await AuthService.changePassword(User, teacherId, currentPassword, newPassword);

	// Invalidate refresh token(s) to force re-login
	await User.findByIdAndUpdate(teacherId, { refreshToken: null });

	return ApiResponse.success(res, {
		message: 'Password changed successfully. Please log in again.',
	});
});

// Dashboard Stats (Teacher-specific)
const getDashboardStats = asyncHandler(async (req, res) => {
	const teacherId = req.userDoc?._id || req.user?.id;
	if (!teacherId) throw ApiError.Unauthorized('Teacher identification missing');

	const TID = new mongoose.Types.ObjectId(teacherId);
	const now = new Date();

	// Compute accurate exam counts + submission metrics against actual Exam & Submission schemas
	const [teacherExams, teacherClassrooms] = await Promise.all([
		Exam.find({ createdBy: TID }).select('title status startTime endTime').lean(),
		Classroom.find({ teacher: TID }).select('students').lean(),
	]);

	const examIds = teacherExams.map(e => e._id);
	const subCountsAgg = examIds.length
		? await Submission.aggregate([
				{ $match: { exam: { $in: examIds } } },
				{
					$group: {
						_id: '$exam',
						submissionsCount: {
							$sum: { $cond: [{ $ne: ['$status', 'in-progress'] }, 1, 0] },
						},
						evaluatedCount: {
							$sum: { $cond: [{ $in: ['$status', ['evaluated', 'published']] }, 1, 0] },
						},
						pendingCount: {
							$sum: { $cond: [{ $in: ['$status', ['submitted', 'evaluating']] }, 1, 0] },
						},
						totalAttempts: { $sum: 1 },
					},
				},
		  ])
		: [];
	const subMap = new Map(subCountsAgg.map(s => [String(s._id), s]));

	let liveCount = 0;
	let scheduledCount = 0;
	let draftCount = 0;
	let pendingSubmissionsTotal = 0;
	const examsToReviewList = [];

	for (const ex of teacherExams) {
		const statusLower = String(ex.status || '').toLowerCase();
		const start = ex.startTime ? new Date(ex.startTime) : null;
		const end = ex.endTime ? new Date(ex.endTime) : null;
		if (statusLower === 'draft') {
			draftCount += 1;
		} else if (statusLower === 'active') {
			if (start && now < start) scheduledCount += 1;
			else if (start && end && now >= start && now <= end) liveCount += 1;
		}
		const statsRow = subMap.get(String(ex._id)) || {
			submissionsCount: 0,
			evaluatedCount: 0,
			pendingCount: 0,
		};
		pendingSubmissionsTotal += statsRow.pendingCount;
		if (statsRow.pendingCount > 0) {
			examsToReviewList.push({
				_id: ex._id,
				title: ex.title,
				submissionsCount: statsRow.submissionsCount,
				evaluatedCount: statsRow.evaluatedCount,
				pendingCount: statsRow.pendingCount,
			});
		}
	}

	const uniqueStudents = new Set();
	for (const cls of teacherClassrooms) {
		for (const sid of cls.students || []) uniqueStudents.add(String(sid));
	}

	const summary = {
		totalExams: teacherExams.length,
		live: liveCount,
		scheduled: scheduledCount,
		draft: draftCount,
		totalEnrolled: uniqueStudents.size,
		pendingSubmissionsTotal,
	};

	const examsToReview = examsToReviewList
		.sort((a, b) => b.pendingCount - a.pendingCount)
		.slice(0, 5);

	// Recent submissions for teacher's exams
	const recentSubmissions = await Submission.aggregate([
		{ $sort: { createdAt: -1 } },
		{
			$lookup: {
				from: 'exams',
				localField: 'exam',
				foreignField: '_id',
				as: 'exam',
			},
		},
		{ $unwind: '$exam' },
		{ $match: { 'exam.createdBy': TID } },
		{
			$lookup: {
				from: 'users',
				localField: 'student',
				foreignField: '_id',
				as: 'student',
			},
		},
		{ $unwind: { path: '$student', preserveNullAndEmptyArrays: true } },
		{
			$project: {
				_id: 1,
				createdAt: 1,
				status: 1,
				totalMarks: 1,
				grade: '$totalMarks',
				'student._id': 1,
				'student.fullname': 1,
				'student.username': 1,
				'exam._id': 1,
				'exam.title': 1,
			},
		},
		{ $limit: 5 },
	]);

	// Open issues count (Issue schema uses assignedTo)
	const openIssuesCount = await Issue.countDocuments({ assignedTo: TID, status: 'open' });

	// Analytics: Score distribution for all teacher's exams
	const scoreDistribution = await Submission.aggregate([
		{
			$lookup: {
				from: 'exams',
				localField: 'exam',
				foreignField: '_id',
				as: 'examDoc',
			},
		},
		{ $unwind: '$examDoc' },
		{ $match: { 'examDoc.createdBy': TID, status: { $in: ['evaluated', 'published'] } } },
		{
			$bucket: {
				groupBy: '$totalMarks',
				boundaries: [0, 20, 40, 60, 80, 101],
				default: 'other',
				output: { count: { $sum: 1 } },
			},
		},
	]);

	// Map buckets to labels
	const bucketLabels = { 0: '0-19', 20: '20-39', 40: '40-59', 60: '60-79', 80: '80-100' };
	const scoreDistChart = (scoreDistribution || [])
		.filter(b => b._id !== 'other')
		.map(b => ({ range: bucketLabels[b._id] || `${b._id}+`, count: b.count }));

	// Analytics: Average score per exam (latest 10 exams)
	const examPerformance = await Submission.aggregate([
		{
			$lookup: {
				from: 'exams',
				localField: 'exam',
				foreignField: '_id',
				as: 'examDoc',
			},
		},
		{ $unwind: '$examDoc' },
		{ $match: { 'examDoc.createdBy': TID, status: { $in: ['evaluated', 'published'] } } },
		{
			$group: {
				_id: '$exam',
				examTitle: { $first: '$examDoc.title' },
				avgScore: { $avg: '$totalMarks' },
				submissions: { $sum: 1 },
				createdAt: { $first: '$examDoc.createdAt' },
			},
		},
		{ $sort: { createdAt: -1 } },
		{ $limit: 10 },
		{
			$project: {
				examTitle: 1,
				avgScore: { $round: ['$avgScore', 1] },
				submissions: 1,
			},
		},
	]);

	// Build normalized response
	const stats = {
		exams: {
			total: Number(summary.totalExams || 0),
			live: Number(summary.live || 0),
			scheduled: Number(summary.scheduled || 0),
			draft: Number(summary.draft || 0),
			totalEnrolled: Number(summary.totalEnrolled || 0),
		},
		issues: {
			open: Number(openIssuesCount || 0),
		},
		submissions: {
			pending: Number(summary.pendingSubmissionsTotal || 0),
		},
		examsToReview: Array.isArray(examsToReview) ? examsToReview : [],
		recentSubmissions: Array.isArray(recentSubmissions) ? recentSubmissions : [],
		analytics: {
			scoreDistribution: scoreDistChart,
			examPerformance: Array.isArray(examPerformance) ? examPerformance : [],
		},
	};

	// teacher info
	const details = await User.findById(teacherId)
		.select('username fullname email phonenumber gender department address createdAt')
		.lean();
	// ensure plain object and strip anything unexpected (defensive)
	if (details) {
		stats.teacher = {
			id: String(details._id ?? teacherId),
			username: details.username ?? '',
			fullname: details.fullname ?? '',
			email: details.email ?? '',
			phonenumber: details.phonenumber ?? '',
			gender: details.gender ?? '',
			department: details.department ?? '',
			address: details.address ?? null,
			createdAt: details.createdAt ?? null,
		};
	} else {
		stats.teacher = null;
	}

	return ApiResponse.success(res, stats, 'Dashboard stats fetched successfully');
});

// Data Export
const exportTeacherProfile = asyncHandler(async (req, res) => {
	const teacherId = req.userDoc?._id || req.user?.id;
	const teacher = await User.findById(teacherId).lean();

	if (!teacher) {
		throw ApiError.NotFound('Teacher not found');
	}

	const data = [
		{
			ID: teacher._id.toString(),
			Username: teacher.username,
			'Full Name': teacher.fullname,
			Email: teacher.email,
			'Phone Number': teacher.phonenumber || '',
			Department: teacher.department || '',
			Gender: teacher.gender || '',
			Street: teacher.address?.street || '',
			City: teacher.address?.city || '',
			State: teacher.address?.state || '',
			'Postal Code': teacher.address?.postalCode || '',
			Country: teacher.address?.country || '',
			'Verified Email': teacher.isEmailVerified ? 'Yes' : 'No',
			'Registered On': new Date(teacher.createdAt).toLocaleString(),
		},
	];

	const csv = generateCSV(data);
	return sendCSVDowload(res, `teacher_profile_${teacher.username}.csv`, csv);
});

const exportTeacherExams = asyncHandler(async (req, res) => {
	const teacherId = req.userDoc?._id || req.user?.id;

	const exams = await Exam.find({ createdBy: teacherId }).lean();

	const data = exams.map(exam => ({
		'Exam ID': exam._id.toString(),
		'Search Code': exam.searchId,
		Title: exam.title,
		Description: exam.description,
		'Duration (mins)': exam.duration,
		'Max Marks': exam.totalMarks || 0,
		Status: exam.status,
		'Created At': new Date(exam.createdAt).toLocaleString(),
		'Start Time': exam.startTime ? new Date(exam.startTime).toLocaleString() : 'Not Set',
		'End Time': exam.endTime ? new Date(exam.endTime).toLocaleString() : 'Not Set',
	}));

	const csv = generateCSV(data);
	return sendCSVDowload(res, `teacher_exams_${teacherId}.csv`, csv);
});

export {
	updateTeacher,
	changePassword,
	getDashboardStats,
	exportTeacherProfile,
	exportTeacherExams,
};
